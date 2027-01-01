#!/usr/bin/env python3
"""Drive a SIMULATED road with the original cluster firmware as the instrument panel.

  lab/road.py                       serve http://127.0.0.1:3861/
  lab/road.py --live DIR            follow one cell's .local-mmi/linux/live
  lab/road.py --live DIR --live-bus read the shared A1 ring directly, without the file preview
  lab/road.py --offline --data-dir DIR
                                    isolate the model from all cluster runs
  lab/road.py pack DRIVE [--start S] [--seconds N]
                                    turn a recorded drive into a REPLAY folder
  lab/road.py report DRIVE [--data-dir DIR] [--machine FILE]
                                    delays, rates and optional JSONL instrument targets

The page sends pedals, steering, selector and switches. The car model of
lab/road_dynamics.py answers, lab/road_link.py hands its values to the active
cluster run and the A1 image of that run returns to the page. The server only
reads the run and writes its input files, so it can start before or after it.
Every drive is recorded in <data-dir>/<utc>/drive.jsonl. While a page is open,
<data-dir>/latest.json carries the simulated car at 20 Hz on CLOCK_MONOTONIC.
By default the base directory is .local-mmi/linux/road.
"""
import argparse
import asyncio
from bisect import bisect_right
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import http
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

import numpy as np
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

from bench import LINUX, LIVE, RUNS, atomic, save, sha256
import dials
import dynamics
import road_dynamics
from road_link import KEYS, REFUSED, SHAPE, Cluster, Plane, instruments, motion, now_us, wind_grade
import road_world

PORT = 3861
UI = Path(__file__).with_name("ui") / "road"
STORE = LINUX / "road"
STEP_S = dynamics.STEP_MS / 1000
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css",
         ".json": "application/json", ".webm": "video/webm"}
POLICY = ("default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self' ws:; "
          "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
LIGHTS = ("off", "parking", "low")
SILENT_S = 0.6  # A page that stops sending releases the pedals.
VIDEO_FPS = 20


class Drive:
    """The car, the road and the switches. One instance, whoever holds the page."""

    def __init__(self, cluster, model="car"):
        self.cluster, self.model = cluster, model
        self.reset()

    def reset(self):
        self.motion, self.world = motion(self.model), road_world.World()
        self.car = self.motion.snapshot()
        self.throttle = self.brake = self.steer = self.ground = 0.0
        self.lights, self.high, self.blink, self.turned = "off", False, None, False
        self.ambient_c, self.note, self.note_s = 20.0, "", 0.0
        self.heard = 0.0

    def say(self, text):
        self.note, self.note_s = text, time.monotonic()

    def lamps(self):
        return dict(lights=self.lights, high=self.high, left=self.blink in ("left", "hazard"),
                    right=self.blink in ("right", "hazard"))

    def step(self):
        """One fixed model step of 25 ms."""
        world = self.world
        if time.monotonic() - self.heard > SILENT_S:
            self.throttle = self.steer = 0.0
        mps = self.car["speed_kmh"] / 3.6 * (self.car["direction"] or 1)
        drag = 1.0 if world.contact() else self.ground if mps else 0.0
        self.motion.pedals(0.0 if drag >= 1 else self.throttle, max(self.brake, drag),
                           world.grade_pct() + wind_grade(mps, world.headwind_mps()), self.ambient_c)
        metres = self.motion.advance()
        self.ground = world.advance(STEP_S, metres, self.steer)
        self.car = self.motion.snapshot()
        for text in world.events:
            self.say(text)
        world.events.clear()
        self._cancel_blinker()

    def _cancel_blinker(self):
        side = {"left": -1, "right": 1}.get(self.blink)
        if side and self.world.steer * side > 0.25:
            self.turned = True
        elif side and self.turned and abs(self.world.steer) < 0.05:
            self.blink, self.turned = None, False

    # Page requests -------------------------------------------------------------

    def pedals(self, message):
        for name, low in (("throttle", 0), ("brake", 0), ("steer", -1)):
            value = message[name]
            if type(value) not in (int, float) or not low <= value <= 1:
                raise ValueError("Unexpected control")
            setattr(self, name, float(value))
        self.heard = time.monotonic()

    def command(self, name, value):
        world = self.world
        if name in ("ignition", "selector"):
            # The model checks the pedal, which may have moved since its last step.
            self.motion.pedals(self.throttle, self.brake, world.grade_pct(), self.ambient_c)
        if name == "ignition":
            self.motion.ignite(self.brake >= 0.1)
            self.car = self.motion.snapshot()
            if self.car["ignition"] and self.car["engine"] == "off":
                self.say("Quadro acceso. Per avviare il motore premi il freno e ripeti.")
        elif name == "selector" and value in tuple("PRNDS"):
            self.motion.select(value)
        elif name == "blink" and value in ("left", "right", "hazard"):
            self.blink, self.turned = None if self.blink == value else value, False
        elif name == "lights" and value in LIGHTS:
            self.lights = value
            self.high = self.high and value == "low"
        elif (name == "lighting" and type(value) is dict and value.keys() <= {"night", "lights"}
              and type(value.get("night")) is bool):
            if "lights" in value:
                self.command("lights", value["lights"])
            # A pending snapshot still references the previous weather dictionary.
            world.weather = dict(world.weather, night=value["night"])
        elif name == "high" and isinstance(value, bool):
            if value and self.lights != "low":
                raise ValueError("Accendi prima gli anabbaglianti.")
            self.high = value
        elif name == "key" and value in KEYS:
            if not self.cluster.state or not self.cluster.state.get("mfl"):
                raise ValueError("Comandi al volante non disponibili.")
            self.cluster.keys.append(value)
        elif name == "assist" and isinstance(value, bool):
            world.assist = value
        elif name == "weather" and isinstance(value, dict):
            wind, origin, ambient = value["wind_kmh"], value["wind_from_deg"], value["ambient_c"]
            if not (0 <= wind <= 80 and 0 <= origin <= 360 and -20 <= ambient <= 45):
                raise ValueError("Condizioni fuori limite.")
            world.weather.update(wind_kmh=float(wind), wind_from_deg=float(origin),
                                 traffic=bool(value["traffic"]), night=bool(value["night"]))
            self.ambient_c = float(ambient)
        elif name == "restart":
            self.reset()
            self.heard = time.monotonic()
        else:
            raise ValueError("Comando sconosciuto.")

    def snapshot(self):
        keep = ("speed_kmh", "tach_rpm", "gear", "selector", "ignition", "engine", "direction", "fuel_l", "range_km",
                "instant_l_100km", "flow_l_h", "coolant_c", "oil_c", "ambient_c", "t_ms", "wheel_power_kw")
        return dict(world=self.world.snapshot(), car={k: self.car[k] for k in keep}, lamps=self.lamps(),
                    blink=self.blink, inputs=dict(throttle=self.throttle, brake=self.brake, steer=self.steer),
                    trip=dict(self.car["trips"]["start"]),
                    note=self.note if time.monotonic() - self.note_s < 5 else "")


class Delays:
    """Host-clock delays of the loop, from the browser event to the painted needle."""

    def __init__(self):
        self.commands = deque(maxlen=400)  # Model values with their time
        self.pending, self.rest = None, deque(maxlen=40)
        self.pedal, self.lag, self.paint = deque(maxlen=40), deque(maxlen=40), deque(maxlen=200)

    def model(self, stamp, car):
        self.commands.append((stamp, car["speed_kmh"], car["tach_rpm"]))

    def pressed(self, stamp, throttle, before):
        """Arm on a pedal pushed from zero while the engine speed needle rests."""
        if before < 0.02 <= throttle and len(self.rest) >= 3 and max(self.rest) - min(self.rest) < 25:
            self.pending = stamp, sum(self.rest) / len(self.rest)

    def painted(self, stamp, captured, reading, log):
        self.paint.append((stamp, stamp - captured))
        rpm = reading and reading["rpm"] and reading["rpm"]["reading"]
        kmh = reading and reading["kmh"] and reading["kmh"]["reading"]
        if type(rpm) in (int, float):
            if self.pending and captured > self.pending[0] and abs(rpm - self.pending[1]) >= 60:
                self.pedal.append((stamp, stamp - self.pending[0]))
                log("pedal", pressed_us=self.pending[0], painted_us=stamp, captured_us=captured,
                    rest_rpm=round(self.pending[1], 1), rpm=rpm)
                self.pending = None
            self.rest.append(rpm)
            while len(self.rest) > 8:
                self.rest.popleft()
        if type(kmh) in (int, float):
            lag = self.crossing(captured, kmh)
            if lag is not None:
                self.lag.append((stamp, stamp - lag))
        if self.pending and stamp - self.pending[0] > 5_000_000:
            self.pending = None

    def crossing(self, captured, kmh):
        """Last time the model had the shown speed, only on a clear ramp."""
        rows = [r for r in self.commands if captured - 4_000_000 < r[0] <= captured]
        if len(rows) < 20 or abs(rows[-1][1] - rows[-20][1]) < 1.5:
            return None
        for (t0, a, _), (t1, b, _) in zip(rows[-2::-1], rows[:0:-1]):
            if a != b and min(a, b) <= kmh <= max(a, b):
                return round(t0 + (t1 - t0) * (kmh - a) / (b - a))
        return None

    @staticmethod
    def middle(rows, since):
        values = sorted(v for stamp, v in rows if stamp > since)
        return round(values[len(values) // 2] / 1000) if values else None

    def public(self):
        now = now_us()
        return dict(pedal_ms=round(self.pedal[-1][1] / 1000) if self.pedal else None,
                    pedal_median_ms=self.middle(self.pedal, 0), pedal_count=len(self.pedal),
                    needle_lag_ms=self.middle(self.lag, now - 15_000_000),
                    capture_to_paint_ms=self.middle(self.paint, now - 10_000_000))


class Page:
    def __init__(self, socket):
        self.socket, self.ready, self.offset_us, self.trip_us = socket, asyncio.Event(), None, None
        self.pending = None


class Hub:
    def __init__(self, directory=LIVE, publish_ms=150, offline=False, model="car", live_bus=False):
        self.offline = offline
        self.directory, self.publish_ms, self.model = directory, publish_ms, model
        self.transport = "offline" if offline else "bus" if live_bus else "file"
        self.pages, self.tasks, self.log_file = set(), [], None
        self.tick = asyncio.Condition()
        self.painted = deque(maxlen=400)

    # Recording -------------------------------------------------------------------

    def log(self, kind, **data):
        if self.log_file:
            self.log_file.write(json.dumps(dict(type=kind, us=now_us(), **data), separators=(",", ":"),
                                           ensure_ascii=False, allow_nan=False) + "\n")

    def open_log(self):
        self.close_log()
        self.cluster = Cluster(self.directory, self.publish_ms)
        if self.transport == "bus":
            from road_bus import BusPlane
            self.plane = BusPlane(self.directory)
        else:
            self.plane = Plane(self.directory)
        self.drive = Drive(self.cluster, self.model)
        utc = datetime.now(timezone.utc)
        folder = STORE / f"{utc:%Y%m%dT%H%M%S%fZ}"
        folder.mkdir(mode=0o700, parents=True)
        self.log_file = (folder / "drive.jsonl").open("x", buffering=1)
        self.drive_id, self.latest = folder.name, STORE / "latest.json"
        self.parked_since_us = None
        self.input_id = self.applied_id = 0
        self.state = self.link = None
        self.delays = Delays()
        self.painted.clear()
        self.log("start", format=1, utc=utc.isoformat(), source="SIMULATED", offline=self.offline,
                 transport=self.transport, step_ms=dynamics.STEP_MS, route_m=road_world.LENGTH_M,
                 model=sha256(Path((dynamics if self.drive.model == "trip" else road_dynamics).__file__)),
                 model_name=self.drive.model, world=sha256(Path(road_world.__file__)))
        print(f"Drive: {folder}", flush=True)

    def close_log(self):
        if self.log_file:
            self.log("end", transport=self.transport, **self.plane.counters())
            self.log_file.close()
            self.log_file = None
            with suppress(FileNotFoundError, ValueError):
                if json.loads(self.latest.read_bytes()).get("drive") == self.drive_id:
                    self.latest.unlink()

    def publish_car(self, car):
        """One coherent simulated sample for a read-only phone consumer, never a SPI receipt."""
        owner = self.cluster.owner
        if car["selector"] not in ("P", "N") or car["speed_kmh"] != 0:
            self.parked_since_us = None
        elif self.parked_since_us is None:
            self.parked_since_us = self.state["host_us"]
        sample = dict(format=1, source="SIMULATED", transport=self.transport, drive=self.drive_id,
                      run=owner and owner["run"], model=self.model, host_us=self.state["host_us"],
                      parked_since_us=self.parked_since_us,
                      tick=self.state["tick"], **{k: car[k] for k in (
                          "speed_kmh", "tach_rpm", "gear", "next_gear", "selector", "direction", "ignition", "engine",
                          "fuel_l", "level_percent", "range_km", "flow_l_h", "instant_l_100km",
                          "coolant_c", "oil_c", "ambient_c")})
        atomic(self.latest, json.dumps(sample, allow_nan=False, separators=(",", ":")).encode())

    # Loops -----------------------------------------------------------------------

    async def run(self):
        """Fixed 25 ms steps on the host clock. A late loop drops time, never steps."""
        due, count = time.monotonic(), 0
        while True:
            now = time.monotonic()
            if now - due > 0.5:
                due = now
            previous = count
            while due <= now:
                self.drive.step()
                due += STEP_S
                count += 1
                if self.applied_id != self.input_id:
                    self.applied_id = self.input_id
                    self.log("applied", input_id=self.applied_id, tick=count, t_ms=self.drive.car["t_ms"],
                             s=self.drive.world.s, **instruments(self.drive.car))
            stamp = now_us()
            self.delays.model(stamp, self.drive.car)
            # Freeze a coherent model tick before yielding to the input reader.
            if count // 2 != previous // 2:
                async with self.tick:
                    self.state = dict(self.drive.snapshot(), host_us=stamp, tick=count, input_id=self.applied_id)
                    # Preserve the data required by both record adapters off the browser wire.
                    car = dict(self.state["car"], level_percent=self.drive.car["level_percent"],
                               trips=self.drive.car["trips"], next_gear=self.drive.car.get("next_gear", self.drive.car["gear"]))
                    self.log("state", **dict(self.state, car=car))
                    self.publish_car(car)
                    self.tick.notify_all()
            if not self.offline:
                events = await asyncio.to_thread(self.cluster.deliver, self.drive.car, self.drive.lamps(), now)
                for event in events:
                    self.log("vehicle", **event)
            await asyncio.sleep(max(0.0, due - time.monotonic()))

    state = None

    async def measure(self):
        while True:
            if not self.offline:
                await asyncio.to_thread(self.cluster.count)
            now = now_us()
            recent = lambda rows: round(sum(us > now - 5_000_000 for us in rows) / 5, 1)
            self.link = dict(self.cluster.public(), plane=self.plane.state, drive=self.drive_id,
                             transport=self.transport, **self.plane.counters(),
                             origin=self.plane.key[0] if self.plane.key else "SIMULATED", offline=self.offline,
                             published_fps=recent(self.plane.published), painted_fps=recent(self.painted),
                             **self.delays.public())
            self.log("link", **self.link)
            await asyncio.sleep(0.5)

    link = None

    async def images(self, page):
        """Send only the tiles that differ from what this page already painted."""
        drawn = last = None
        while True:
            async with self.plane.changed:
                await self.plane.changed.wait_for(lambda: self.plane.key != last)
                last, pixels = self.plane.key, self.plane.pixels
            if last is None:
                drawn = None
                await page.socket.send(json.dumps(dict(type="blank", plane=self.plane.state)))
                continue
            # The opaque canvas starts black. Ignore BGRX padding when skipping black tiles.
            if drawn is None:
                changed = (np.bitwise_or.reduce(pixels, axis=(1, 3)) & 0x00ffffff) != 0
            else:
                changed = (pixels != drawn).any((1, 3))
            tiles = np.flatnonzero(changed).astype("<u4")
            page.ready.clear()
            reading = asyncio.create_task(asyncio.to_thread(dials.read, pixels.tobytes()))
            body = pixels.transpose(0, 2, 1, 3)[changed]
            page.pending = last, len(tiles), reading
            try:
                await page.socket.send(struct.pack("<2I", last[1], len(tiles)) + tiles.tobytes() + body.tobytes())
                await page.ready.wait()
            finally:
                page.pending = None
                reading.cancel()
            drawn = pixels

    async def states(self, page):
        while True:
            async with self.tick:
                await self.tick.wait()
                state = self.state
            await page.socket.send(json.dumps(dict(state, type="state", link=self.link)))
            self.log("telemetry", input_id=state["input_id"], tick=state["tick"])

    async def receive(self, page):
        async for raw in page.socket:
            now, message = now_us(), json.loads(raw)
            kind = message.get("type")
            stamp = now
            if page.offset_us is not None and type(message.get("at")) in (int, float):
                stamp = min(now, int(message["at"] * 1000 + page.offset_us))
            if kind == "clock":
                await page.socket.send(json.dumps(dict(type="clock", at=message["at"], host_us=now)))
            elif kind == "offset" and type(message.get("offset_us")) in (int, float):
                page.offset_us, page.trip_us = message["offset_us"], message.get("trip_us")
            elif kind == "pedals":
                before = self.drive.throttle, self.drive.brake, self.drive.steer
                self.drive.pedals(message)
                self.delays.pressed(stamp, self.drive.throttle, before[0])
                if message.get("changed") or before != (self.drive.throttle, self.drive.brake, self.drive.steer):
                    self.input_id += 1
                    self.log("input", input_id=self.input_id, at_us=stamp, received_us=now,
                             clock_rtt_us=page.trip_us if "at" in message else None,
                             throttle=self.drive.throttle, brake=self.drive.brake,
                             steer=self.drive.steer, device=str(message.get("device"))[:12])
            elif kind in ("received", "painted") and page.pending:
                key, tiles, reading = page.pending
                if message.get("frame") != key[1] or page.ready.is_set():
                    continue
                # Hidden pages and the replay view consume tiles without showing A1.
                if kind == "painted":
                    self.on_painted(key, tiles, await reading, stamp)
                page.ready.set()
            elif kind == "road":
                self.log("page", fps=message.get("fps"), width=message.get("width"), height=message.get("height"))
            elif kind == "command":
                self.on_command(message)

    def on_painted(self, key, tiles, reading, stamp):
        origin, frame, captured, digest, _ = key[:5]
        self.painted.append(stamp)
        self.delays.painted(stamp, captured, reading, self.log)
        self.log("frame", frame=frame, captured_us=captured, painted_us=stamp,
                 origin=origin, sha256=digest, tiles=tiles, transport=self.transport,
                 **({"bus": key[5]} if self.transport == "bus" else {}),
                 **{k: v and v["reading"] for k, v in reading.items()})

    def on_command(self, message):
        name, value = message.get("name"), message.get("value")
        refused = None
        try:
            self.drive.command(name, value)
        except (ValueError, KeyError, TypeError) as error:
            refused = REFUSED.get(str(error), str(error) if str(error).endswith(".") else "Comando non accettato.")
            self.drive.say(refused)
        self.log("command", name=name, value=value, refused=refused)

    async def serve(self, socket):
        page = Page(socket)
        if not self.pages:
            self.open_log()
            self.tasks = [asyncio.create_task(self.run()), asyncio.create_task(self.measure())]
            if not self.offline:
                self.tasks.append(asyncio.create_task(self.plane.watch()))
        self.pages.add(page)
        jobs = [asyncio.create_task(job(page)) for job in (self.receive, self.images, self.states)]
        try:
            done, _ = await asyncio.wait(jobs + self.tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (ConnectionClosed, json.JSONDecodeError, KeyError, ValueError, TypeError) as error:
            if not isinstance(error, ConnectionClosed):
                print(f"page closed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        finally:
            self.pages.discard(page)
            if not self.pages:
                jobs += self.tasks
            for task in jobs:
                task.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            if not self.pages:
                self.close_log()


# HTTP ---------------------------------------------------------------------------

def replays():
    rows = []
    for path in sorted(STORE.glob("*/replay.json"), reverse=True):
        with suppress(OSError, ValueError, KeyError):
            head = json.loads(path.read_bytes())["about"]
            rows.append(dict(name=path.parent.name, **head))
    return rows


def answer(status, body=b"", kind="text/plain"):
    headers = Headers({"Content-Type": kind, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                       "X-Content-Type-Options": "nosniff", "Content-Security-Policy": POLICY,
                       "Cross-Origin-Resource-Policy": "same-origin", "Connection": "close"})
    return Response(status, http.HTTPStatus(status).phrase, headers, body)


async def static(connection, request):
    port = connection.local_address[1]
    if request.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
        return answer(403)
    path = request.path.split("?")[0]
    if path == "/drive":
        return None
    if path == "/route.json":
        return answer(200, await asyncio.to_thread(lambda: json.dumps(road_world.route()).encode()), TYPES[".json"])
    if path == "/replays.json":
        return answer(200, (await asyncio.to_thread(lambda: json.dumps(replays()).encode())), TYPES[".json"])
    if found := re.fullmatch(r"/replay/(\w{1,40})/(replay\.json|cluster\.webm)", path):
        file = STORE / found[1] / found[2]
    elif re.fullmatch(r"/(?:vendor/)?[a-z.]{1,40}", path) or path == "/":
        file = UI / (path[1:] or "index.html")
    else:
        return answer(404)
    try:
        return answer(200, await asyncio.to_thread(file.read_bytes), TYPES[file.suffix])
    except (OSError, KeyError):
        return answer(404)


async def main(port, publish_ms, offline=False, directory=LIVE, model="car", live_bus=False):
    STORE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not os.access(STORE, os.W_OK | os.X_OK):
        raise PermissionError(f"Drive directory is not writable: {STORE}")
    if not offline:
        directory.mkdir(mode=0o700, exist_ok=True)
    hub = Hub(directory, publish_ms, offline, model, live_bus)
    origins = [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]
    # A paused debugger or a busy software renderer must not close the page, so no ping deadline.
    async with serve(hub.serve, "127.0.0.1", port, process_request=static, origins=origins, compression=None,
                     ping_interval=None, max_size=65536, write_limit=2**20):
        print(f"http://127.0.0.1:{port}/", flush=True)
        await asyncio.get_running_loop().create_future()


# Recorded drives ------------------------------------------------------------------

def load(folder):
    rows = [json.loads(line) for line in (folder / "drive.jsonl").read_text().splitlines()]
    if not rows or rows[0]["type"] != "start" or rows[0]["format"] != 1:
        raise ValueError("Not a recorded drive")
    return rows


def run_of(rows):
    names = [r["run"] for r in rows if r["type"] == "link" and r["run"]]
    return max(set(names), key=names.count) if names else None


def pack(folder, start, seconds, runs=RUNS):
    """Make a fixed-rate replay from the A1 frames acknowledged by this page."""
    import capture

    rows = load(folder)
    states = [r for r in rows if r["type"] == "state"]
    links = [r for r in rows if r["type"] == "link" and r["run"]]
    paints = [r for r in rows if r["type"] == "frame"]
    video = folder / "cluster.webm"
    if video.exists() or (folder / "replay.json").exists():
        raise ValueError("A replay already exists for this drive")
    if rows[-1]["type"] != "end" or not states or not paints or len({r["run"] for r in links}) != 1:
        raise ValueError("Replay requires a completed drive with confirmed paints from one run")
    run = links[0]["run"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", run):
        raise ValueError("Invalid run name")
    first = states[0]["us"] + int(start * 1e6)
    begin = max(first, paints[0]["painted_us"])
    end = min(states[-1]["us"], first + int(seconds * 1e6), paints[-1]["painted_us"] + 1_000_000 // VIDEO_FPS)
    count = (end - begin) * VIDEO_FPS // 1_000_000
    end = begin + count * 1_000_000 // VIDEO_FPS
    inside = [r for r in states if begin <= r["us"] <= end]
    if len(inside) < 2:
        raise ValueError("No replayable interval")
    published = json.loads((runs / run / "published.json").read_bytes())
    files = {}
    for path in (runs / run).glob("live-*"):
        if match := re.fullmatch(r"live-(\d+)\.bgrx(?:\.zlib)?", path.name):
            files[int(match[1])] = path
    by_sha = {row["sha256"]: files[row["frame"]] for row in published if row["frame"] in files}
    manifest = {(r["frame"], r["monotonic_us"]): r["sha256"] for r in published if r["plane"] == "A1"}
    times = [r["painted_us"] for r in paints]
    if times != sorted(times):
        raise ValueError("Paint timestamps are out of order")
    used = set()
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        output = Path(temp) / video.name
        command = ["ffmpeg", "-n", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr0", "-s", "1920x720", "-r",
                   str(VIDEO_FPS), "-i", "-", "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "30", "-row-mt", "1",
                   "-deadline", "good", "-cpu-used", "4", "-pix_fmt", "yuv444p", str(output)]
        current = None
        with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
            for n in range(count):
                stamp = begin + n * 1_000_000 // VIDEO_FPS
                paint = paints[bisect_right(times, stamp) - 1]
                digest = manifest.get((paint["frame"], paint["captured_us"]))
                if digest not in by_sha or digest != paint.get("sha256", digest):
                    raise ValueError(f"No matching A1 image for frame {paint['frame']}")
                if digest != current:
                    data = capture.decode(by_sha[digest])
                    if hashlib.sha256(data).hexdigest() != digest:
                        raise ValueError(f"A1 image mismatch for frame {paint['frame']}")
                    current = digest
                    used.add(digest)
                encoder.stdin.write(data)
        if encoder.returncode:
            raise ValueError("ffmpeg failed")
        os.link(output, video)
    distinct = len(used)
    save(folder / "replay.json", dict(
        about=dict(utc=rows[0]["utc"], run=run, seconds=count / VIDEO_FPS, fps=VIDEO_FPS,
                   origin="REPLAY", start_us=begin,
                   distinct_images=distinct, sha256=sha256(video)),
        states=[dict(us=r["us"] - begin, **{k: v for k, v in r.items() if k not in ("us", "type")}) for r in inside],
        links=[dict(us=r["us"] - begin, **{k: v for k, v in r.items() if k not in ("us", "type")})
               for r in links]))
    print(json.dumps(dict(folder=str(folder), run=run, seconds=(end - begin) / 1e6, distinct_images=distinct,
                          video_mb=round(video.stat().st_size / 1e6, 1))))


def span(values):
    if not values:
        return None
    low, middle, high = np.percentile(values, (5, 50, 95))
    return dict(n=len(values), p5=round(float(low), 1), p50=round(float(middle), 1), p95=round(float(high), 1),
                max=round(float(max(values)), 1))


def input_timing(rows, client):
    """Track only the input actually used by a tick. Faster updates can supersede each other."""
    inputs = {r["input_id"]: r for r in rows if r["type"] == "input" and "input_id" in r}
    applied = {r["input_id"]: r["us"] for r in rows if r["type"] == "applied"}
    sent, received = {}, {}
    ticks = {}
    for r in rows:
        if r["type"] == "telemetry":
            ticks[r["tick"]] = r["input_id"]
            if r["input_id"]:
                sent.setdefault(r["input_id"], r["us"])
    for r in client:
        if ticks.get(r["tick"]) != r["input_id"]:
            raise ValueError("Client telemetry does not match the recorded drive")
        if r["input_id"]:
            received.setdefault(r["input_id"], r["us"])
    if not inputs:
        return None
    if not received.keys() <= sent.keys() <= applied.keys() <= inputs.keys():
        raise ValueError("Unmatched input identifiers")

    def delays(times, start):
        samples = [(end - inputs[i][start]) / 1000 for i, end in times.items()
                   if start == "received_us" or inputs[i].get("clock_rtt_us") is not None]
        if any(t < 0 for t in samples):
            raise ValueError("Inconsistent input clocks")
        return span(samples)

    return dict(applied=len(applied), sent=len(sent), observed=len(received),
                superseded_before_step=len(inputs) - len(applied), without_send=len(applied) - len(sent),
                clock_rtt_ms=span([r["clock_rtt_us"] / 1000 for r in inputs.values() if r.get("clock_rtt_us") is not None]),
                receive_to_step_ms=delays(applied, "received_us"), receive_to_send_ms=delays(sent, "received_us"),
                page_to_step_ms=delays(applied, "at_us"), page_to_send_ms=delays(sent, "at_us"),
                page_to_playwright_ms=delays(received, "at_us"))


def machine_rows(states):
    """Time-indexed simulated targets. A live adapter supplies its own instance and sequence."""
    for r in states:
        car, world = r["car"], r["world"]
        yield dict(source="SIMULATED", elapsed_us=r["us"] - states[0]["us"], tick=r.get("tick"),
                   input_id=r.get("input_id"), inputs=r["inputs"], target=instruments(car),
                   car=car, lamps=r["lamps"], trip=r["trip"],
                   world={k: world[k] for k in ("s", "d", "steer", "grade_pct", "limit_kmh")})


def report(folder, machine=None):
    """Recompute every figure from the raw rows. Lag is the shift that best aligns needle and model."""
    rows = load(folder)
    states, frames = ([r for r in rows if r["type"] == kind] for kind in ("state", "frame"))
    if len(states) < 2 or any(a["us"] >= b["us"] for a, b in zip(states, states[1:])):
        raise ValueError("Expected at least two ordered drive states")
    client_file = folder / "client.jsonl"
    client = list(map(json.loads, client_file.read_text().splitlines())) if client_file.exists() else []
    seconds = (states[-1]["us"] - states[0]["us"]) / 1e6
    result = dict(drive=folder.name, run=run_of(rows), seconds=round(seconds, 3), complete=rows[-1]["type"] == "end",
                  source=rows[0]["source"], offline=rows[0].get("offline"), states=len(states),
                  model_hz=round((states[-1]["tick"] - states[0]["tick"]) / seconds, 2) if "tick" in states[0] else None,
                  state_hz=round((len(states) - 1) / seconds, 2), input_timing=input_timing(rows, client),
                  client_states=len(client), peak_kmh=round(max(r["car"]["speed_kmh"] for r in states), 2),
                  route_m=round(states[-1]["world"]["s"] - states[0]["world"]["s"]),
                  commands=sum(r["type"] == "command" for r in rows), inputs=sum(r["type"] == "input" for r in rows),
                  refused=sum(r["type"] == "command" and bool(r["refused"]) for r in rows))
    links = [r for r in rows if r["type"] == "link" and r["plane"] == "live" and r["run"] and r["input"]]
    result["frame_count"] = len(frames)
    result["transport"] = rows[0].get("transport", "offline" if rows[0].get("offline") else "file")
    if result["transport"] == "bus":
        result["bus"] = rows[-1].get("bus")
        result["dma_verified_paints"] = sum(r["bus"]["dma_verified"] for r in frames)
        result["latch_to_paint_ms"] = span([(r["painted_us"] - r["bus"]["latch_us"]) / 1000 for r in frames])
    if frames:
        result["capture_to_paint_ms"] = span([(r["painted_us"] - r["captured_us"]) / 1000 for r in frames])
        if all("tiles" in r for r in frames):
            result["changed_frames"] = sum(r["tiles"] > 0 for r in frames)
            result["distinct_frames"] = len({r["sha256"] for r in frames})
        if len(frames) > 1:
            gaps = [(b["painted_us"] - a["painted_us"]) / 1000 for a, b in zip(frames, frames[1:])]
            result["paint_gap_ms"] = span(gaps)
            result["paint_gaps_over_100_ms"] = sum(gap > 100 for gap in gaps)
            if sum(gaps) > 0:
                result["painted_per_s"] = round(1000 * len(gaps) / sum(gaps), 2)
    at = np.array([r["us"] for r in states], float) / 1000
    if links and len(frames) > 20 and frames[-1]["painted_us"] > frames[0]["painted_us"]:
        shown = np.array([r["captured_us"] for r in frames], float) / 1000
        for name, key in (("kmh", "speed_kmh"), ("rpm", "tach_rpm")):
            model = np.array([r["car"][key] for r in states], float)
            needle = np.array([r[name] if type(r[name]) in (int, float) else np.nan for r in frames], float)
            valid = np.isfinite(needle)
            if valid.sum() <= 20 or np.ptp(model) == 0 or np.ptp(needle[valid]) == 0:
                continue
            errors = {shift: float(np.sqrt(np.mean((np.interp(shown[valid] - shift, at, model) - needle[valid]) ** 2)))
                      for shift in range(0, 6001, 20)}
            best = min(errors, key=errors.get)
            result[f"{name}_lag"] = dict(shift_ms=best, rms_after=round(errors[best], 2), rms_before=round(errors[0], 2))
    result["pedal_to_needle_ms"] = span([(r["painted_us"] - r["pressed_us"]) / 1000 for r in rows
                                         if r["type"] == "pedal" and links])
    for key in ("a1_fps", "published_fps", "ack_ms"):
        result[key] = span([r[key] for r in links if r.get(key) is not None])
    vehicle = [r for r in rows if r["type"] == "vehicle"]
    if vehicle:
        requests = sum(r["action"] == "request" for r in vehicle)
        matched = [(r["observed_us"] - r["issued_us"]) / 1000 for r in vehicle if r.get("matched")]
        mismatched = sum(r.get("matched") is False for r in vehicle)
        result["vehicle"] = dict(requests=requests, matched=len(matched), mismatched=mismatched,
                                 unobserved=requests - len(matched) - mismatched,
                                 request_to_state_ms=span(matched), over_100_ms=sum(x > 100 for x in matched))
    result["road_fps"] = span([r["fps"] for r in rows if r["type"] == "page" and r["fps"] is not None])
    if machine is not None:
        if not result["complete"]:
            raise ValueError("Cannot export a drive without an end record")
        with machine.open("x") as stream:
            for sample in machine_rows(states):
                stream.write(json.dumps(sample, allow_nan=False, separators=(",", ":")) + "\n")
    return result


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", nargs="?", choices=("serve", "pack", "report"), default="serve")
    parser.add_argument("drive", nargs="?", help="Drive folder name under --data-dir")
    parser.add_argument("--port", type=int, default=PORT)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--offline", action="store_true", help="Disable all access to the active cluster")
    source.add_argument("--live", type=Path, default=LIVE, help="Private live directory of one emulated cluster")
    parser.add_argument("--live-bus", action="store_true", help="Read A1 directly from live.bus, never fall back to files")
    parser.add_argument("--model", choices=("car", "trip"), default="car", help="Use U32 Car or the original Trip model")
    parser.add_argument("--data-dir", type=Path, default=STORE, help="Parent directory of recorded drives")
    parser.add_argument("--machine", type=Path, help="Export simulated targets to a new JSONL file with report")
    parser.add_argument("--publish-ms", type=int, default=150, help="Shortest interval between two speed commands")
    parser.add_argument("--start", type=float, default=0, help="Seconds after the start of the drive")
    parser.add_argument("--seconds", type=float, default=3600)
    args = parser.parse_args()
    if not 3000 <= args.port <= 65535 or args.publish_ms < 1:
        parser.error("Use a port in 3000..65535 and a positive command interval")
    if args.offline and args.action == "pack":
        parser.error("pack requires a recorded cluster run")
    if args.live_bus and (args.offline or args.action != "serve"):
        parser.error("--live-bus requires a live road server")
    STORE = args.data_dir.resolve()
    if args.machine and args.action != "report":
        parser.error("--machine requires report")
    if args.action == "serve":
        with suppress(KeyboardInterrupt):
            asyncio.run(main(args.port, args.publish_ms, args.offline, args.live.resolve(), args.model, args.live_bus))
    elif not args.drive or not re.fullmatch(r"\w{1,40}", args.drive):
        parser.error("Name one recorded drive")
    elif args.action == "pack":
        if not shutil.which("ffmpeg"):
            parser.error("ffmpeg is needed to pack a drive")
        if not (0 <= args.start < float("inf") and 0 < args.seconds < float("inf")):
            parser.error("Use a nonnegative start and a positive duration")
        try:
            pack(STORE / args.drive, args.start, args.seconds, args.live.resolve().parent / "runs")
        except (OSError, KeyError, ValueError, TypeError) as error:
            parser.error(str(error))
    else:
        try:
            result = report(STORE / args.drive, args.machine)
            print(json.dumps(result, indent=2, allow_nan=False))
            if not result["complete"]:
                raise SystemExit("Incomplete drive: missing end record")
        except (OSError, KeyError, ValueError, TypeError) as error:
            parser.error(str(error))
