#!/usr/bin/env python3
"""Offline synthetic phone, either standalone or a local source for the P3853 lab player.

The standalone mode emulates the head unit. With --project-run the separate
original P3853 guest owns the serial port. No smartphone protocol is emulated.
"""
import argparse
import asyncio
import base64
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager, suppress
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import signal
import struct
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aiohttp
from aiohttp import web
import numpy as np
from PIL import Image

import bench  # noqa: F401  puts source/tools on the path
import mmi_j285_viewer as viewer
from phone import link
from phone.journey import Journey
from phone.kombi import AUDIO, HOME_PENDING, HOME_RETURNED, INSTRUMENTS, NAVI, PHONE, HeadUnit, now_us

HERE = Path(__file__).resolve().parent
WIDTH, HEIGHT = 1920, 720
CONTEXTS = {"map": NAVI, "music": AUDIO, "phone": PHONE, "instruments": INSTRUMENTS}
# The part of the original centre that shows the picture, measured on A1 with a coordinate grid.
AREA = [691, 206, 539, 384]
WINDOW = [560, 120, 800, 480]
MARK_BITS, MARK_CELL = 18, 10
CONTEXT_WAIT_US = 8_000_000
CLUSTER_INPUT_S = .22                        # The J285 publishes at most five vehicle values per second


def wall_us():
    return time.time_ns() // 1000


def read_mark(pixels, x, y):
    """Decode the frame number that ui/screens.js draws into the cluster picture."""
    row = pixels[y + MARK_CELL // 2 - 1:y + MARK_CELL // 2 + 1]
    cells = [row[:, x + i * MARK_CELL + 3:x + i * MARK_CELL + 7, :3].mean() for i in range(MARK_BITS)]
    white, black = cells[-2:]
    if white < 90 or white - black < 60:
        return None
    middle = (white + black) / 2
    word = sum(int(c > middle) << i for i, c in enumerate(cells[:-2]))
    n, check = word & 4095, word >> 12
    return n if check == (n ^ n >> 4 ^ n >> 8) & 15 else None


class ClusterMusic:
    """Optional read-only music card for this lab run's synthetic cluster."""
    # Hashes of the front PNGs extracted from the two Suite urbana FLAC files.
    covers = {
        "Via dei Portici": "57a4f4eb2277e38e1468f2c1b4b7c264cb25f258b14277cd753b4e1ed65f4566",
        "Viali al tramonto": "47fd7c777520cbcd59c250da01c440ebcd122009a3a629ad629e600a1a1e7235",
    }

    def __init__(self, args, clock=time.monotonic_ns):
        self.clock, self.ns = clock, 0
        self.path = self.stamp = self.card = self.png = None
        self.sent, self.titles = set(), OrderedDict()
        if args.road and re.fullmatch(r"L[0-9]{3,5}", args.project_run or ""):
            directory = bench.RUNS / args.project_run / "phone"
            if args.output == directory and directory.resolve() == directory:
                self.path = directory / "livi-media.json"

    def update(self, row):
        ns, title, pos = row["ns"], row["track"], row["position_ms"]
        if not (type(ns) is int and max(self.ns, 1) <= ns <= self.clock() and title in self.covers
                and row.get("kind", "audio") == "audio" and row.get("source", "DISK") == "DISK"
                and type(pos) is int and 0 <= pos <= 60_000
                and type(row["duration_ms"]) is int and row["duration_ms"] == 60_000
                and type(row["playing"]) is bool):
            return
        try:
            png = base64.b64decode(row.get("cover_png_b64", ""), validate=True)
        except (ValueError, TypeError):
            png = b""
        self.png = png if png and hashlib.sha256(png).hexdigest() == self.covers[title] else None
        self.ns = ns
        self.card = dict(title=title, playing=row["playing"], position_s=pos / 1000,
                         duration_s=row["duration_ms"] / 1000, cover=bool(self.png))

    def read(self):
        # No file keeps the original player. A present but unusable sample clears the card.
        try:
            stat = self.path.lstat()
            stamp = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
            if stamp != self.stamp:
                self.stamp, self.card, self.png = stamp, None, None
                if stat.st_nlink == 1 and self.path.parent.resolve() == self.path.parent:
                    self.update(json.loads(viewer.read_private(self.path, 200_000)))
            if self.card and 0 <= self.clock() - self.ns <= 2_000_000_000:
                title = self.card["title"]
                if self.png and title not in self.sent:
                    with Image.open(BytesIO(self.png)) as image:
                        pixels = image.resize((170, 170), Image.Resampling.LANCZOS).convert("RGBA")
                    self.sent.add(title)
                    return dict(self.card, cover=base64.b64encode(pixels.tobytes()).decode("ascii"))
                return self.card
        except FileNotFoundError:
            self.stamp = self.card = self.png = None
            return None
        except (OSError, ValueError, TypeError, KeyError, RecursionError, RuntimeError):
            pass
        return {"title": None}

    def vehicle(self, sample, content):
        if self.path is not None and content == "music":
            card = self.read()
            if card is not None:
                self.titles[sample["seq"]] = card["title"]
                if len(self.titles) > 8:
                    self.titles.popitem(last=False)
                return dict(sample, cluster_music=card)
        return sample


class Meter:
    """Rate over the last three seconds and delays of one stream."""

    def __init__(self):
        self.times, self.total = deque(), 0

    def add(self, delay_us=None):
        self.total += 1
        self.times.append((time.monotonic(), delay_us))

    def report(self):
        now = time.monotonic()
        while self.times and now - self.times[0][0] > 3:
            self.times.popleft()
        delays = sorted(delay / 1000 for _, delay in self.times if delay is not None)
        return dict(fps=round(len(self.times) / 3, 1), total=self.total,
                    delay_ms=round(delays[len(delays) // 2], 1) if delays and self.times else None)


class Car:
    def __init__(self, args, head_unit, stream):
        self.args, self.head_unit, self.stream = args, head_unit, stream
        self.cluster_music = ClusterMusic(args)
        self.journey = Journey()
        self.journey.running = args.drive
        self.inputs = viewer.Vehicle(args.live) if args.live else None
        self.run_id = args.project_run or (args.output.name if head_unit else None)
        self.run_dir = args.output.parent if args.project_run else args.output
        self.call_focus = None
        if self.cluster_music.path and os.environ.get("A3_LIVI_FOCUS_RUN") == self.run_id:
            from livi.call_focus import Publisher
            self.call_focus = Publisher(self.run_dir, self.run_id, bench.atomic)
        self.plane = None
        if args.live_bus:
            from road_bus import BusPlane
            self.plane = BusPlane(args.live)
        self.csi_fallback_ms = max(100, args.csi_ms) if args.csi_pacing == "display" else None
        self.csi_latch = (0, 0)
        self.a1_samples = []
        self.driving = False
        self.area = [712, 218, 496, 352] if args.project_run else AREA
        self.linked = self.video_enabled = False
        self.movie_on_a1_us = 0
        self.content, self.layout, self.night = "instruments", "orizzonte", True
        self.shown = "instruments"           # Content after an automatic change for a call
        self.packages, self.meta, self.vehicle = {}, {}, {}
        self.picture_meta = OrderedDict()
        self.phone = self.process = None
        self.desks, self.latest = {}, {}
        self.dispatched = OrderedDict()
        self.meters = {name: Meter() for name in ("central", "cluster", "ultra", "a1", "a1_picture",
                                                   "raster", "desk", "desk0", "desk3")}
        self.samples, self.log, self.events = {}, [], []
        self.audio_panel = bool(args.movie) or os.environ.get("A3_PHONE_SURFACE") == "audio"
        self.scripted_calls = {"act=call", "act=answer", "act=hangup"} <= {
            step.partition(":")[2] for step in getattr(args, "scenario", "").split(",")}
        self.audio_phase, self.audio_since = None, None
        self.note("phone.surface", surface="audio" if self.audio_panel or args.project_run else "native",
                  source="SIMULATED", run=self.run_id, road=args.road, live_bus=args.live_bus,
                  csi_ms=args.csi_ms, csi_pacing=args.csi_pacing, csi_fallback_ms=self.csi_fallback_ms,
                  phone_hz=args.phone_hz, movie_fps=args.movie_fps, scripted_calls=self.scripted_calls,
                  cluster_hz=args.cluster_hz, ultra_hz=args.ultra_hz,
                  renderer=os.environ.get("A3_PHONE_RENDERER", "serial"))
        self.window, self.native = None, None
        self.movie_latest = None
        self.movie_since_us = None
        self.movie_changed = asyncio.Event()
        self.seq = 0
        self.ready = False
        self.stopped = asyncio.Event()

    def note(self, name, **details):
        self.events.append(dict(us=now_us(), wall_us=wall_us(), name=name, **details))
        print(name, details, flush=True)

    # Phone

    def setup(self):
        return dict(type="car", cluster_area=self.area, cluster_window=WINDOW, content=self.shown, night=self.night,
                    layout=self.layout, packages=self.packages, scripted_calls=self.scripted_calls,
                    cluster_hz=self.args.cluster_hz, ultra_hz=self.args.ultra_hz)

    async def start_phone(self):
        if self.stopped.is_set() or self.process and self.process.returncode is None:
            return
        if self.process:
            await self.stop_phone()
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", str(HERE / "phone.py"), f"http://127.0.0.1:{self.args.port}/ui/phone.html",
            stdout=sys.stdout, stderr=sys.stderr, start_new_session=True)
        self.note("phone.started", pid=self.process.pid)

    async def stop_phone(self):
        process = self.process
        if process is None:
            return
        sent = False
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
                sent = True
        code = await process.wait()
        if self.process is process:
            self.process = None
        self.note("phone.stopped", pid=process.pid, returncode=code)
        if code and not (sent and code == -signal.SIGTERM):
            raise ChildProcessError(f"Phone exited with status {code}")

    async def tell_phone(self, message):
        if self.phone and not self.phone.closed:
            await self.phone.send_json(message)

    def local_page(self, request):
        return (request.host in {f"127.0.0.1:{self.args.port}", f"localhost:{self.args.port}"}
                and request.headers.get("Origin") == f"http://{request.host}")

    async def link(self, request):
        if not self.local_page(request):
            raise web.HTTPForbidden
        socket = web.WebSocketResponse(max_msg_size=8 << 20, heartbeat=20, compress=False)
        await socket.prepare(request)
        if self.phone and not self.phone.closed:
            await self.phone.close()
        self.picture_meta.clear()
        self.meta, self.window = {}, None
        self.phone = socket
        if self.call_focus:
            self.call_focus.reset()
        self.cluster_music.sent.clear()
        self.cluster_music.titles.clear()
        try:
            async for message in socket:
                if self.phone is not socket:
                    break
                if message.type == aiohttp.WSMsgType.TEXT:
                    await self.phone_text(json.loads(message.data))
                elif message.type == aiohttp.WSMsgType.BINARY:
                    try:
                        await self.picture(*link.parse(message.data))
                    except ValueError as error:
                        self.note("picture.rejected", reason=str(error))
        finally:
            if self.phone is socket:
                self.phone, self.window, self.meta = None, None, {}
                self.picture_meta.clear()
                self.latest.pop(link.CENTRAL, None), self.latest.pop(link.ULTRA, None)
                if self.call_focus:
                    self.call_focus.reset()
                self.note("phone.link.closed")
                self.refresh_cluster()
                await self.announce()
        return socket

    async def phone_text(self, message):
        if message.get("type") == "hello" and message.get("protocol") == "a3-phone-link/1":
            for text in message["packages"][:8]:
                item = link.package(text)
                self.packages[item["name"]] = item
                self.note("package.accepted", package=item["name"], sha256=item["sha256"])
            self.note("phone.linked", streams=message["streams"])
            self.refresh_cluster()
            await self.phone.send_json(self.setup())
            await self.announce()
        elif message.get("type") == "meta":
            before = self.meta.get("call", {}).get("state", "idle")
            self.meta = {k: message[k] for k in ("seq", "turn", "track", "call")}
            self.meta["content"] = message.get("content")
            # A cluster worker can finish after metadata for the next vehicle tick.
            self.picture_meta[self.meta["seq"]] = self.meta
            while len(self.picture_meta) > 4:
                self.picture_meta.popitem(last=False)
            if self.call_focus:
                self.call_focus.meta(message["seq"], message["call"]["state"])
            if message["call"]["state"] != before:
                self.note("call." + message["call"]["state"])
                self.refresh_cluster()
                await self.phone.send_json(self.setup())
                await self.announce()
            await self.tell_desks(dict(type="meta", **self.meta))

    def refresh_cluster(self):
        """A call takes the centre while it lasts. Without a phone the instruments come back."""
        busy = self.meta.get("call", {}).get("state", "idle") != "idle"
        previous = self.shown
        self.shown = "instruments" if not self.phone else "phone" if busy and self.content != "instruments" else self.content
        if self.ready and previous != self.shown:
            self.movie_on_a1_us = 0
            self.write_state("content", content=self.shown)
        if self.head_unit:
            # One simulated multimedia presentation can contain multiple phone widgets.
            slot = "music" if self.audio_panel and self.shown != "instruments" else self.shown
            if self.audio_panel:
                if slot == "instruments":
                    self.audio_phase = self.audio_since = None
                elif self.audio_phase:
                    return  # A change of widget must not cancel an in-flight Audio or BC request.
                else:
                    self.audio_phase = "initial"
            self.head_unit.show(CONTEXTS[slot])

    def follow_audio(self):
        """One explicit BC return if Audio was acknowledged but ID2 keeps reporting home."""
        if self.audio_phase not in ("initial", "returning", "retry"):
            return
        peer = self.head_unit
        with peer.lock:
            state = peer.snapshot()
            returning = self.audio_phase == "returning"
            target = INSTRUMENTS if returning else AUDIO
            if peer.target != target:
                self.audio_phase = self.audio_since = None
                return
            if not state["synchronized"] or state["context"] != target:
                self.audio_since = None
                return
            if not returning and state["granted"]:
                self.note("audio.confirmed", attempt=self.audio_phase, cluster=state["cluster"])
                self.audio_phase = "confirmed"
                return
            # A local BC grant can precede the cluster's B1/24 confirmation.
            expected = HOME_RETURNED if returning else HOME_PENDING
            accepted = state["granted"] if returning else peer.request and peer.request["accepted"]
            if not accepted or bytes(state["cluster"]) != expected:
                self.audio_since = None
                return
            # Only distinct ID2 timestamps can advance the interval.
            if self.audio_since is None:
                self.audio_since = state["cluster_us"]
            if state["cluster_us"] - self.audio_since < CONTEXT_WAIT_US:
                return
            self.audio_since = None
            if returning:
                self.audio_phase = "retry"
                self.note("audio.reselect", cluster=state["cluster"])
                peer.show(AUDIO)
            else:
                self.note("audio.missing", attempt=self.audio_phase, cluster=state["cluster"])
                if self.audio_phase == "initial":
                    self.audio_phase = "returning"
                    peer.show(INSTRUMENTS)
                else:
                    self.audio_phase = "unconfirmed"

    async def picture(self, head, body):
        arrived = wall_us()
        name = ("central", "cluster", "ultra")[head["display"]]
        if head["display"] == link.CENTRAL and self.shown == "video" and self.video_enabled:
            return
        self.log.append((name, head["seq"], head["sample_us"], head["started_us"], head["drawn_us"], arrived, len(body)))
        self.meters[name].add(arrived - head["sample_us"])
        if head["display"] == link.CLUSTER:
            meta = self.picture_meta.pop(head["seq"], None)
            if not meta or self.window and head["seq"] <= self.window[0]["seq"]:
                return
            head["content"] = meta["content"]
            head["call"] = meta["call"]["state"]
            head["track"] = meta["track"]["title"]
            if head["content"] == "music":
                head["track"] = self.cluster_music.titles.pop(head["seq"], head["track"])
            self.window = head, body
            return
        self.latest[head["display"]] = head
        data = struct.pack("<BxxxIQ", head["display"], head["seq"], head["sample_us"]) + body
        await self.tell_desks(data)

    async def movie_picture(self, number, stamp, jpeg, *, sample_us=None):
        now = wall_us()
        sample = sample_us if sample_us is not None else now - (now_us() - stamp)
        self.meters["central"].add(now - sample)
        self.meters["raster"].add(now - sample)
        self.log.append(("movie", number, sample, now, stamp, 0, len(jpeg)))
        await self.tell_desks(struct.pack("<BxxxIQ", link.CENTRAL, number, sample) + jpeg)

    # Original cluster

    def movie_allowed(self, stamp=None):
        """Check the local model as well as the actual SPI state, including in-flight requests."""
        from video.standstill import parked
        if self.shown != "video" or self.stopped.is_set():
            return False
        if self.args.project_run:
            if not self.linked or self.journey.running:
                return False
        else:
            status = self.head_unit.snapshot()
            if not status["granted"] or status["context"] != AUDIO:
                return False
        if self.args.road or not self.args.project_run:
            road = self.road_sample()
            if not road or road.get("speed_kmh") != 0 or road.get("selector") not in ("P", "N"):
                return False
            # A brief change of gear can happen between two CSI samples.
            since = road.get("parked_since_us", 0)
            if stamp is not None and not (type(since) is int and 0 <= since <= stamp):
                return False
        return parked(self.inputs, self.args.root)

    async def feed_cluster(self):
        if not self.args.movie:
            await self.stream_pictures()
            return
        from phone.movie import Movie
        if self.args.movie_fps is None:
            async with Movie(self.args.movie, self.args.output, interval_us=self.args.csi_ms * 1000) as decoder:
                await self.stream_pictures(decoder)
            return
        async with Movie(self.args.movie, self.args.output, interval_us=0, fps=self.args.movie_fps) as decoder:
            async with asyncio.TaskGroup() as group:
                group.create_task(self.central_movie(decoder))
                group.create_task(self.stream_pictures())

    def update_permission(self):
        enabled = self.movie_allowed()
        if self.video_enabled != enabled:
            self.movie_since_us = now_us() if enabled else None
            self.note("movie.permitted", value=enabled)
            if not self.args.project_run:
                self.movie_changed.set()
        self.video_enabled = enabled
        if not enabled:
            self.movie_latest = None
        return enabled

    def movie_current(self, stamp):
        """A quick return to Park must not restore a sample from the previous permission."""
        since = self.movie_since_us
        return since is not None and since <= stamp and 0 <= now_us() - stamp < 250_000

    async def central_movie(self, decoder):
        """Send a fresh pair to the centre immediately. CSI consumes only the newest tile."""
        while not self.stopped.is_set():
            enabled = self.update_permission()
            pair = await decoder.sample(parked=enabled)
            if not enabled:
                await asyncio.sleep(.02)
                continue
            if pair and self.update_permission() and self.movie_current(pair[1]) and self.movie_allowed(pair[1]):
                number, stamp, tile, jpeg = pair
                seq = (1 << 31) | number
                sample = wall_us() - (now_us() - stamp)
                await self.movie_picture(seq, stamp, jpeg, sample_us=sample)
                if self.update_permission() and self.movie_current(stamp):
                    self.movie_latest = seq, stamp, tile, sample

    async def pace_csi(self):
        """Take only the newest verified A1 latch. Never queue credits or phone pictures."""
        if not self.stream.events:
            return dict(csi_trigger="startup")
        sent = self.stream.events[-1]["sent_us"]
        while (remaining := sent + self.args.csi_ms * 1000 - now_us()) > 0:
            await asyncio.sleep(remaining / 1e6)
        deadline = sent + self.csi_fallback_ms * 1000
        async with self.plane.changed:
            while True:
                key = self.plane.key
                if key:
                    proof = key[5]
                    latch = proof["attachment"], proof["latch"]
                    trigger_us = now_us()
                    if (proof["dma_verified"] and latch > self.csi_latch and proof["latch_us"] > sent
                            and 0 <= trigger_us - key[2] <= self.csi_fallback_ms * 1000):
                        self.csi_latch = latch
                        return dict(csi_trigger="display", a1_attachment=latch[0], a1_latch=latch[1],
                                    a1_latch_us=proof["latch_us"], a1_sequence=proof["sequence"],
                                    a1_frame=key[1], a1_committed_us=key[2], csi_trigger_us=trigger_us)
                remaining = deadline - now_us()
                if remaining <= 0:
                    # The cluster needs annotation rows even before its first flip.
                    return dict(csi_trigger="timeout")
                try:
                    await asyncio.wait_for(self.plane.changed.wait(), remaining / 1e6)
                except TimeoutError:
                    continue

    async def stream_pictures(self, decoder=None):
        """Compose the phone picture in black, publish it and keep the annotation rows alive."""
        loop, shown = asyncio.get_running_loop(), None
        canvas = np.zeros((HEIGHT, WIDTH, 4), np.uint8)

        def publish(head, body):
            x, y, w, h = head["area"]
            canvas[y:y + h, x:x + w] = np.frombuffer(body, np.uint8).reshape(h, w, 4)
            return self.stream.raster(canvas.tobytes())
        while not self.stopped.is_set():
            trigger = await self.pace_csi() if self.csi_fallback_ms else {}
            if self.stopped.is_set():
                break
            began = time.monotonic()
            self.follow_audio()
            sending_movie = self.shown == "video"
            if decoder or self.args.movie_fps:
                pair = None
                if decoder:
                    pair = await decoder.sample(parked=self.update_permission())
                    if pair and self.update_permission() and self.movie_current(pair[1]):
                        number, stamp, tile, jpeg = pair
                        # The vehicle and the decoder count independently. Reserve the high bit for film.
                        self.movie_latest = (1 << 31) | number, stamp, tile, wall_us() - (now_us() - stamp)
                latest, self.movie_latest = self.movie_latest, None
                if latest and self.update_permission() and self.movie_current(latest[1]):
                    from phone.movie import frame_bgrx
                    seq, stamp, tile, sample = latest
                    start = wall_us()
                    raster = await asyncio.to_thread(lambda: self.stream.raster(frame_bgrx(tile, seq, AREA)))
                    self.log.append(("raster", seq, sample, start, wall_us(), raster, 0))
                    shown = dict(seq=seq, content="video", stamp=stamp)
                    if self.update_permission() and self.movie_current(stamp) and self.movie_allowed(stamp):
                        self.samples[seq & 4095] = sample, seq
                        if pair:
                            await self.movie_picture(seq, stamp, jpeg, sample_us=sample)
                if (shown and shown.get("content") == "video"
                        and (not self.update_permission() or not self.movie_current(shown["stamp"]))):
                    shown = None
            if (self.window and self.window[0] is not shown and self.shown not in ("instruments", "video")
                    and self.window[0].get("content") == self.shown):
                shown, body = self.window
                start = wall_us()
                number_ = await loop.run_in_executor(None, publish, shown, body)
                self.samples[shown["seq"] & 4095] = shown["sample_us"], shown["seq"]
                self.log.append(("raster", shown["seq"], shown["sample_us"], start, wall_us(), number_, 0))
                self.meters["raster"].add(wall_us() - shown["sample_us"])
            film = shown is not None and shown.get("content") == "video"
            permitted = bool(shown and self.window and self.shown != "instruments" and sending_movie == film)
            check = None
            if film:
                stamp = shown["stamp"]
                permitted = permitted and self.movie_current(stamp)

                def check():
                    return self.movie_allowed(stamp) and self.movie_current(stamp)

            await asyncio.to_thread(self.stream.send, permitted, permit=check,
                                    phone_seq=shown["seq"] if shown else None,
                                    content=shown.get("content") if shown else None,
                                    call=shown.get("call") if shown else None,
                                    track=shown.get("track") if shown else None, **trigger)
            if not self.csi_fallback_ms:
                await asyncio.sleep(max(.001, self.args.csi_ms / 1000 - (time.monotonic() - began)))

    async def watch_a1(self):
        """Forward every new A1 picture and measure how old the phone picture inside it is."""
        path, last, loop = self.args.live, None, asyncio.get_running_loop()
        last_source = None
        frames = viewer.Frames(path) if not self.plane else None

        def encode(raw):
            pixels = np.frombuffer(raw, np.uint8).reshape(HEIGHT, WIDTH, 4)
            x, y, w, h = self.area
            found = read_mark(pixels, x + w // 2 - MARK_BITS * MARK_CELL // 2, y + h - 36)
            from io import BytesIO
            out = BytesIO()
            Image.frombuffer("RGB", (WIDTH, HEIGHT), raw, "raw", "BGRX").save(out, "JPEG", quality=88)
            return found, out.getvalue()

        def load(previous):
            key, token, bmp = frames.read(previous)
            if not bmp or key[4] != "A1":
                return None
            return *encode(memoryview(bmp)[54:]), key[1], key[2], token

        while not self.stopped.is_set():
            if self.plane:
                async with self.plane.changed:
                    await self.plane.changed.wait_for(lambda: self.plane.key != last)
                    last, pixels = self.plane.key, self.plane.pixels
                if last is None:
                    self.native = None
                    continue
                frame, stamp = last[1:3]
                found, picture = await asyncio.to_thread(encode, memoryview(pixels).cast("B"))
                self.a1_samples.append(dict(frame=frame, sha256=last[3], **last[5]))
            else:
                await asyncio.sleep(.01)
                try:
                    loaded = await loop.run_in_executor(None, load, last)
                except (OSError, ValueError, TimeoutError):
                    self.native = None
                    continue
                if not loaded:
                    continue
                found, picture, frame, stamp, last = loaded
            published = wall_us() - (now_us() - stamp)
            measured = self.head_unit or self.shown not in ("instruments", "video")
            sample = self.samples.get(found, (None, None)) if found is not None and measured else (None, None)
            if self.head_unit and sample[1] is not None and sample[1] & (1 << 31):
                self.movie_on_a1_us = stamp
            self.log.append(("a1", sample[1] if sample[1] is not None else -1, sample[0] or 0, published, wall_us(), frame, 0))
            self.meters["a1"].add()
            if sample[0] and sample != last_source and 0 <= published - sample[0] < 5_000_000:
                self.meters["a1_picture"].add(published - sample[0])
                last_source = sample
            self.native = struct.pack("<BxxxIQ", 3, frame, published) + picture
            await self.tell_desks(self.native)

    # Vehicle

    def road_sample(self):
        try:
            road = json.loads((self.run_dir / "drives/latest.json").read_bytes())
            if (road["format"] == 1 and road["source"] == "SIMULATED" and road["run"] == self.run_id
                    and 0 <= now_us() - road["host_us"] <= 500_000):
                return road
        except (OSError, KeyError, ValueError, TypeError):
            pass
        return None

    async def drive(self):
        due, last = 0, time.monotonic()
        period = 1 / self.args.phone_hz
        tick = last + period
        while not self.stopped.is_set():
            await asyncio.sleep(max(0, tick - time.monotonic()))
            now = time.monotonic()
            # Keep the cadence on the monotonic clock and skip missed ticks without bursts.
            tick += period * (1 + max(0, int((now - tick) / period)))
            elapsed = min(.2, now - last)
            if self.args.road:
                # The road controller owns SPI. Follow only acknowledged speed and RPM.
                status = self.inputs.status()
                if status:
                    self.journey.speed = status["speed_kmh"] / 3.6
                    self.journey.rpm = status["tach_rpm"]
                    self.journey.at = (self.journey.at + self.journey.speed * elapsed) % self.journey.length
                self.journey.gear = "–"
                if road := self.road_sample():
                    self.journey.gear = road["gear"] if road["selector"] in ("D", "S") else road["selector"]
                    self.journey.coolant_c, self.journey.fuel_l = road["coolant_c"], road["fuel_l"]
            else:
                self.journey.advance(elapsed)
            last = now
            self.seq += 1
            self.vehicle = dict(type="vehicle", source="SIMULATED", seq=self.seq, host_us=wall_us(),
                                running=self.journey.running, **self.journey.state())
            if self.call_focus and self.phone:
                self.call_focus.tick(self.seq, road)
            packet = self.cluster_music.vehicle(self.vehicle, self.shown) if self.phone else self.vehicle
            await asyncio.gather(self.tell_phone(packet), self.tell_desks(self.vehicle))
            if self.journey.running:
                self.driving = True
            if now >= due and not self.args.road and (self.head_unit or self.args.project_run and self.driving):
                due = now + CLUSTER_INPUT_S
                settled = self.request_signal()
                if settled and not self.journey.running and self.journey.speed == 0:
                    self.driving = False

    def request_signal(self, key=None):
        state = self.inputs.status() if self.inputs else None
        if not state or "pending" in state and not state["expired"]:
            return False
        speed, rpm = round(self.vehicle["speed_kmh"]), round(self.vehicle["tach_rpm"] / 10) * 10
        if not key and (speed, rpm) == (state["speed_kmh"], state["tach_rpm"]):
            return True
        message = dict(instance=state["instance"], seq=state["seq"], speed_kmh=speed, tach_rpm=rpm)
        if key:
            message.update(key=key, speed_kmh=state["speed_kmh"], tach_rpm=state["tach_rpm"])
        self.inputs.send(message)
        return False

    # Dashboard

    async def desk(self, request):
        if not self.local_page(request):
            raise web.HTTPForbidden
        socket = web.WebSocketResponse(max_msg_size=65536, heartbeat=20, compress=False)
        await socket.prepare(request)
        self.desks[socket] = asyncio.Lock()
        try:
            await socket.send_json(self.state())
            if self.native:
                await socket.send_bytes(self.native)
            async for message in socket:
                if message.type == aiohttp.WSMsgType.TEXT:
                    data = json.loads(message.data)
                    if data.get("type") == "shown":
                        self.receipt(socket, data)
                    else:
                        await self.command(data)
        finally:
            if socket is next(iter(self.desks), None):
                self.dispatched.clear()
            self.desks.pop(socket, None)
        return socket

    def receipt(self, socket, data):
        # Count only the first connected page, even when a mobile preview is also open.
        key = tuple(data.get(field) for field in ("display", "seq", "sample_us"))
        if socket is not next(iter(self.desks), None) or any(type(v) is not int for v in key):
            return
        sent = self.dispatched.pop(key, None)
        if sent is None:
            return
        display, seq, sample = key
        ack = now_us()
        age = ack - sent[0] + sent[1]
        self.meters["desk" if display == link.ULTRA else f"desk{display}"].add(age)
        self.log.append((f"desk{display}", seq, sample, sample + age, sent[0], ack, 0))

    async def tell_desks(self, message):
        async def send(socket, lock):
            if isinstance(message, bytes) and lock.locked():
                return                        # A slow page loses pictures, never metadata
            async with lock:
                try:
                    if isinstance(message, bytes) and socket is next(iter(self.desks), None):
                        key = struct.unpack_from("<BxxxIQ", message)
                        self.dispatched[key] = (now_us(), wall_us() - key[2])
                        while len(self.dispatched) > 256:
                            self.dispatched.popitem(last=False)
                    await (socket.send_bytes(message) if isinstance(message, bytes) else socket.send_json(message))
                except (ConnectionError, RuntimeError):
                    pass
        await asyncio.gather(*(send(*item) for item in list(self.desks.items())))

    def state(self):
        kombi = self.head_unit.snapshot() if self.head_unit else None
        if self.args.project_run:
            kombi = dict(synchronized=self.linked, granted=self.linked, context=AUDIO if self.linked else None,
                         cluster=None)
        return dict(type="state", offline=self.args.offline, ready=self.ready, phone=bool(self.phone), packages=self.packages,
                    run=self.args.project_run, road=self.args.road, movie=bool(self.args.movie),
                    speed=self.vehicle.get("speed_kmh"), video_enabled=self.video_enabled,
                    movie_since_us=None if self.args.project_run else self.movie_since_us,
                    video_on_a1=bool(self.movie_on_a1_us and 0 <= now_us() - self.movie_on_a1_us < 1_000_000),
                    content=self.content, shown=self.shown, layout=self.layout, night=self.night,
                    call_state=self.meta.get("call", {}).get("state", "idle"),
                    running=self.journey.running, cluster=kombi and dict(
                        synchronized=kombi["synchronized"], context=kombi["context"], state=kombi["cluster"],
                        confirmed=kombi["granted"] and self.audio_phase not in ("initial", "returning", "retry")),
                    meters={k: m.report() for k, m in self.meters.items()})

    async def announce(self):
        state = self.state()
        if self.args.project_run and self.args.road:
            self.write_state("panel", source="SIMULATED", call=state["call_state"], connected=state["phone"],
                             content=state["content"], shown=state["shown"])
        await self.tell_desks(state)

    async def command(self, message):
        kind, value = message.get("type"), message.get("value")
        if self.call_focus:
            self.call_focus.command(kind, value)
        if kind == "content" and (value in CONTEXTS or value == "video" and self.args.movie):
            self.content = value
            self.refresh_cluster()
        elif kind == "layout" and value in self.packages:
            self.layout = value
        elif kind == "night":
            self.night = bool(value)
        elif kind == "drive" and not self.args.road:
            self.journey.running = bool(value)
        elif kind == "phone":
            await (self.start_phone() if value else self.stop_phone())
        elif kind == "touch":
            await self.tell_phone(dict(type="touch", x=float(message["x"]), y=float(message["y"])))
            return
        elif kind == "act" and value in ("call", "play", "next", "previous", "answer", "hangup"):
            self.note("command", kind=kind, value=value)
            await self.tell_phone(dict(type="act", name=value))
            return
        elif kind == "context" and self.head_unit:  # Laboratory only: ask for a context by its number
            self.head_unit.show(int(value))
            return
        elif kind == "view" and not self.args.road and (self.head_unit or self.args.project_run):
            self.request_signal("view")
            return
        else:
            return
        self.note("command", kind=kind, value=value)
        await self.tell_phone(self.setup())
        await self.announce()

    async def report(self):
        while not self.stopped.is_set():
            # A queued local film frame must not outlive the previous permission.
            try:
                await asyncio.wait_for(self.movie_changed.wait(), 1)
            except TimeoutError:
                pass
            self.movie_changed.clear()
            await self.announce()

    def write_state(self, kind, **fields):
        if self.args.road and (self.head_unit or self.args.project_run):
            if self.run_dir.name != self.run_id:
                raise ValueError("The road controller and the phone must own the same run")
            row = dict(run=self.run_id, host_us=now_us(), **fields)
            bench.atomic(self.run_dir / f"phone-{kind}.json", json.dumps(row).encode())

    async def play(self, scenario):
        """Timed commands after the cluster is ready: second:kind=value,..."""
        while self.head_unit and not (self.head_unit.synchronized and self.native):
            await asyncio.sleep(.1)
        self.note("ready")
        self.ready = True
        self.write_state("content", content=self.shown)
        self.write_state("ready")
        start = time.monotonic()
        for step in filter(None, scenario.split(",")):
            at, _, order = step.partition(":")
            kind, _, value = order.partition("=")
            await asyncio.sleep(max(0, start + float(at) - time.monotonic()))
            await self.command(dict(type=kind, value={"on": True, "off": False}.get(value, value)))

    def save(self):
        output = self.args.output
        if self.plane:
            offers = self.stream.events
            counts = Counter(row.get("csi_trigger", "fixed") for row in offers)
            gaps = [b["host_us"] - a["host_us"] for a, b in zip(offers, offers[1:])]
            csi = dict(mode=self.args.csi_pacing, min_ms=self.args.csi_ms, fallback_ms=self.csi_fallback_ms,
                       offers=len(offers), fixed=counts["fixed"], startup=counts["startup"],
                       display=counts["display"], timeout=counts["timeout"],
                       min_gap_us=min(gaps, default=None), max_gap_us=max(gaps, default=None))
            (output / "phone-a1.json").write_text(json.dumps(dict(
                run=self.run_id, source="HYBRID", clock="CLOCK_MONOTONIC", csi=csi,
                **self.plane.counters(), samples=self.a1_samples)) + "\n")
        (output / "phone-events.json").write_text(json.dumps(self.events, indent=1) + "\n")
        with (output / "phone-streams.csv").open("w") as out:
            out.write("kind,seq,sample_us,a_us,b_us,c,bytes\n")
            out.writelines(",".join(map(str, row)) + "\n" for row in self.log)


async def serve(args, head_unit=None, stream=None):
    car = Car(args, head_unit, stream)
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, car.stopped.set)
    app = web.Application()
    app.add_routes([web.get("/", lambda _: web.FileResponse(HERE / "ui/desk.html")), web.get("/link", car.link),
                    web.get("/desk", car.desk), web.get("/route.json", lambda _: web.FileResponse(HERE / "route.json")),
                    web.static("/ui", HERE / "ui"), web.static("/packages", HERE / "packages")])
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", args.port).start()
    print(f"http://127.0.0.1:{args.port}/", flush=True)
    jobs = [car.drive(), car.report(), car.play(args.scenario)]
    if car.plane:
        jobs.append(car.plane.watch())
    if head_unit:
        jobs += [car.feed_cluster(), car.watch_a1()]
    elif args.project_run:
        from projection import feed_phone
        jobs += [feed_phone(car, args.project_run), car.watch_a1()]
    tasks = [asyncio.create_task(job) for job in jobs]
    projection_task = tasks[-2] if args.project_run or head_unit and args.movie else None
    errors = []

    @contextmanager
    def collect_errors():
        try:
            yield
        except BaseException as exc:
            errors.append(exc)

    stopped = asyncio.create_task(car.stopped.wait())
    with collect_errors():
        if args.phone:
            await car.start_phone()
        while not stopped.done():
            done, _ = await asyncio.wait([stopped, *tasks], return_when=asyncio.FIRST_COMPLETED)
            for task in done - {stopped}:
                tasks.remove(task)
                task.result()

    async def shutdown():
        car.stopped.set()
        if projection_task is not None:
            await asyncio.wait([projection_task], timeout=3)
        cancelled = set()
        for task in tasks:
            if task.done() or task.cancelling():
                continue
            if task is projection_task:
                from phone.movie import PROJECTION_STOP
                task.cancel(PROJECTION_STOP)
            elif task.cancel():
                cancelled.add(task)
        # A decoder still draining after the grace period must not keep the phone alive.
        with collect_errors():
            await car.stop_phone()
        await asyncio.wait([stopped, *tasks])
        for task in tasks:
            if task in cancelled and task.cancelled():
                continue
            with collect_errors():
                task.result()
        with collect_errors():
            car.save()
        with collect_errors():
            await runner.cleanup()

    # A caller cancellation must be reported after the children have been reaped.
    closing = asyncio.create_task(shutdown())
    while not closing.done():
        with collect_errors():
            await asyncio.wait([closing])
    closing.result()
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise BaseExceptionGroup("Phone service failed", errors)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--root", type=Path, help="Run directory with the QEMU sockets")
    parser.add_argument("--live", type=Path)
    parser.add_argument("--port", type=int, default=3858)
    parser.add_argument("--scenario", default="")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--project-run", help="Offer pictures to the original P3853 lab player")
    parser.add_argument("--movie", type=Path, help="Local film for a confirmed stationary vehicle")
    parser.add_argument("--movie-fps", type=int, choices=(30, 60), default=os.environ.get("A3_MOVIE_FPS"),
                        help="Decouple the centre from CSI using this source rate on the live bus")
    parser.add_argument("--road", action="store_true", help="Follow acknowledged road inputs without writing to SPI")
    parser.add_argument("--live-bus", action="store_true", help="Read A1 directly from the standalone ring")
    parser.add_argument("--phone-hz", type=int, choices=(20, 30, 60), default=os.environ.get("A3_PHONE_HZ", "20"))
    parser.add_argument("--cluster-hz", type=float, default=os.environ.get("A3_CLUSTER_HZ"))
    parser.add_argument("--ultra-hz", type=float, default=os.environ.get("A3_ULTRA_HZ"))
    parser.add_argument("--csi-ms", type=int, default=os.environ.get("A3_CSI_MS", "50"))
    parser.add_argument("--no-phone", dest="phone", action="store_false")
    parser.add_argument("--drive", action="store_true")
    args = parser.parse_args()
    args.csi_pacing = os.environ.get("A3_CSI_PACING", "fixed")
    if args.csi_pacing not in ("fixed", "display"):
        parser.error("A3_CSI_PACING must be fixed or display")
    if args.csi_pacing == "display" and not (args.root and args.live_bus and (args.root / "csi-ring").is_file()):
        parser.error("Display pacing requires standalone --live-bus and a CSI ring")
    if sum(map(bool, (args.project_run, args.offline, args.root))) != 1 or args.root and not args.live:
        parser.error("Choose --offline, --root with --live, or --project-run")
    if args.road and (args.offline or args.drive) or args.live_bus and not args.root:
        parser.error("Road needs an exclusive live controller. The live bus requires --root.")
    if args.phone_hz not in (20, 30, 60) or not 16 <= args.csi_ms <= 500:
        parser.error("Use a 20, 30 or 60 Hz phone and a CSI period from 16 to 500 ms")
    if any(hz is not None and not 1 <= hz <= args.phone_hz for hz in (args.cluster_hz, args.ultra_hz)):
        parser.error("Secondary streams must run between 1 Hz and the phone rate")
    if args.movie and (not (args.project_run or args.road and args.live_bus) or not args.movie.is_file()):
        parser.error("Choose a local movie with --project-run or --road --live-bus")
    if args.movie_fps is not None and (args.movie_fps not in (30, 60)
                                       or not (args.root and args.road and args.live_bus and args.movie)):
        parser.error("--movie-fps needs 30 or 60 Hz and a standalone --movie with --road --live-bus")
    if args.project_run:
        args.live = bench.LIVE
    if args.offline or args.project_run:
        args.output.mkdir(parents=True, exist_ok=True)
        asyncio.run(serve(args))
        return
    from phone.cluster_stream import ClusterStream
    with HeadUnit(args.root, args.output) as head_unit:
        stream = ClusterStream(args.root, args.output, head_unit)
        try:
            asyncio.run(serve(args, head_unit, stream))
        finally:
            stream.close()


if __name__ == "__main__":
    main()
