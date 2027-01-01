"""Adapters between the road page, the simulated car and the original cluster.

motion()   wraps the road Car model (pedals, selector, start and stop)
           or the original Trip model from lab/dynamics.py.
Cluster    finds the active run and speaks its inputs. Speed, engine speed and
           wheel keys use the viewer contract that every --input run has. All
           other records need a run with --records (records.bin) or --signals
           (signals.bin). Without them the page still works with two needles.
Plane      follows the published A1 image.

Record layouts and scales: docs/evidence/H24 to H26 and the L4C tables of
docs/phase2/G. Values are SIMULATED, the picture that comes back is not.
"""
import asyncio
from collections import deque
from contextlib import suppress
import ctypes
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import time

import numpy as np

from bench import RUNS, atomic
import dynamics
import mmi_j285_board as board
import mmi_j285_viewer as viewer
import road_dynamics

KEYS = tuple(viewer.MFL_KEYS)
MASS_KG, DRAG = 1500.0, 0.40  # Same road load as both vehicle models.
POSITIONS = {"P": 1, "R": 2, "N": 3, "D": 4, "S": 5}
ODOMETER_KM = 18_250.0  # Laboratory value. The model has only trip counters.
REFUSED = {
    "Start needs the brake and P or N": "Premi il freno e seleziona P o N per avviare.",
    "The tank is empty": "Il serbatoio è vuoto.",
    "The selector needs ignition": "Inserisci l'accensione prima di usare il cambio.",
    "Leaving P needs the brake": "Premi il freno per uscire da P.",
    "Stop before selecting P": "Ferma la vettura prima di selezionare P.",
    "Stop before parking or changing direction": "Ferma la vettura prima di cambiare direzione.",
    "Stop before changing direction": "Ferma la vettura prima di cambiare direzione.",
}


def now_us():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1000


def wind_grade(mps, headwind_mps):
    """Express the extra air drag of a headwind as the slope with the same force."""
    air = mps + headwind_mps
    return 100 * DRAG * (air * abs(air) - mps * abs(mps)) / (MASS_KG * 9.80665)


# Vehicle models -----------------------------------------------------------------

class CarMotion:
    """Mutable Car with commands checked by the model."""

    def __init__(self):
        self.car = road_dynamics.Car(fuel_l=38.0, ambient_c=20.0, coolant_c=88.0, oil_c=92.0)

    def pedals(self, throttle, brake, grade_pct, ambient_c):
        self.car.command(dict(throttle=throttle, brake=brake, ambient_c=ambient_c,
                              grade_pct=max(-30.0, min(30.0, grade_pct))))

    def select(self, position):
        self.car.command(dict(selector=position))

    def ignite(self, held):
        """The start button: engine on with the brake, instruments only without it."""
        if self.car.ignition and self.car.engine != "off":
            if abs(self.car.mps) > 0.3:
                raise ValueError("Stop before parking or changing direction")
            self.car.command(dict(ignition="off"))
        elif held:
            self.car.command(dict(ignition="start"))
        else:
            self.car.command(dict(ignition="off" if self.car.ignition else "on"))

    def advance(self):
        """One fixed step. Return the signed metres covered."""
        before = self.car.mps
        self.car.advance(1)
        return (before + self.car.mps) / 2 * road_dynamics.STEP_MS / 1000

    def snapshot(self):
        row = self.car.snapshot()
        row["trips"] = {name: dict(value, seconds=value["time_s"]) for name, value in row["trips"].items()}
        return row


class TripMotion:
    """The integrated base: immutable Trip and Driver, ignition means a running engine."""

    def __init__(self):
        self.trip = dynamics.Trip(dynamics.Temperatures(88.0, 92.0, 20.0), 38.0, dynamics.Driver())
        self.inputs = self.trip.driver

    def _set(self, **change):
        inputs = replace(self.inputs, **change)
        self.trip.advance(0, inputs)
        self.inputs = inputs

    def pedals(self, throttle, brake, grade_pct, ambient_c):
        self._set(throttle=throttle, brake=brake, grade_pct=max(-30.0, min(30.0, grade_pct)), ambient_c=ambient_c)

    def select(self, position):
        if position != "P" and self.inputs.selector == "P" and self.inputs.brake < 0.1:
            raise ValueError("Leaving P needs the brake")
        self._set(selector=position)

    def ignite(self, held):
        if self.inputs.ignition and self.trip.speed_kmh:
            raise ValueError("Stop before parking or changing direction")
        if not self.inputs.ignition and not (held and self.inputs.selector in "PN"):
            raise ValueError("Start needs the brake and P or N")
        self._set(ignition=not self.inputs.ignition)

    def advance(self):
        before = self.trip.distance_km
        self.trip = self.trip.advance(dynamics.STEP_MS, self.inputs)
        return 1000 * (self.trip.distance_km - before) * (self.trip.direction or 1)

    def snapshot(self):
        row = self.trip.snapshot()
        trip = dict(distance_km=row["distance_km"], seconds=row["engine_s"], fuel_l=row["burned_l"],
                    mean_l_100km=row["mean_l_100km"], mean_kmh=None)
        return dict(row, engine="running" if row["engine_running"] else "off",
                    range_km=row["range_km"] or 0.0, trips=dict(start=trip, refuel=trip, long=trip))


def motion(model="car"):
    return TripMotion() if model == "trip" else CarMotion()


# Records ------------------------------------------------------------------------

def _clamp(value, high):
    return max(0, min(high, round(value)))


def instruments(car):
    """Values shared by the live viewer request and the offline machine trace."""
    return dict(speed_kmh=_clamp(car["speed_kmh"], 300), tach_rpm=_clamp(car["tach_rpm"], 8000))


def _memory(trip):
    km, seconds = trip["distance_km"], trip["seconds"]
    return struct.pack(">IIHHhH4B", _clamp(km * 1000, 2**32 - 1), int(seconds // 60),
                       _clamp(100 * (trip["mean_l_100km"] or 0), 65535), 0, 0,
                       _clamp(360000 * km / seconds if seconds else 0, 65535), 0, 0, 0, 0)


def fast_records(car, lamps):
    """Driver controls. A pair of payloads alternates with the flasher."""
    on = car["ignition"]
    position = POSITIONS[car["selector"]] if on else 0
    gear = bytearray(24)
    gear[0], gear[1], gear[2], gear[8] = max(0, car.get("next_gear", car["gear"])), max(0, car["gear"]), position, position
    telltales = bytearray(18)
    if on and lamps["high"]:
        telltales[10] = 3
    telltales[12] = 2 * (on and lamps["lights"] == "low")
    telltales[15] = 2 * (lamps["lights"] != "off")
    left, right = lamps["left"], lamps["right"]
    flash = left or right
    return {
        0x101: [bytes(gear)],
        0x0f9: [bytes(telltales)],
        0x02f: [bytes((left, right)), b"\0\0"] if flash else [b"\0\0"],
        0x02e: [b"\1", b"\0"] if flash else [b"\0"],
    }


def slow_records(car):
    """Fluids, distances and consumption. The sender limits their rate."""
    reach = _clamp(10 * car["range_km"], 9990)
    flow, rate = car["flow_l_h"], car["instant_l_100km"]
    if rate is None:
        rate = flow  # Below walking pace the HMI labels this field l/h.
    trips = car["trips"]
    return {
        0x048: [b"\1"],
        0x043: [bytes([0] * 8 + [2] + [0] * 3)],  # Metric units, L/100 km
        0x023: [struct.pack(">6I10B", reach, 9990, reach, 9990, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0)],
        0x0e0: [struct.pack(">hBBB", round(10 * car["ambient_c"]), 1, 0, int(car["ambient_c"] <= 4))],
        0x055: [struct.pack(">hBB", round(100 * car["coolant_c"]), 1, 1)],
        0x0e1: [struct.pack(">hBB", round(car["oil_c"]) + 60, 0, 1)],
        0x0f5: [struct.pack(">H", _clamp(10 * car["level_percent"], 1000))],
        0x014: [b"\1"], 0x015: [b"\1"],
        0x01b: [struct.pack(">4H2B", _clamp(100 * rate, 65535), _clamp(100 * flow, 65535), 0, 0, 0, 0)],
        0x0df: [struct.pack(">II2B", _clamp(1000 * (ODOMETER_KM + trips["start"]["distance_km"]), 2**32 - 1), 0, 0, 0)],
        0x025: [_memory(trips["start"])], 0x021: [_memory(trips["long"])], 0x027: [_memory(trips["refuel"])],
    }


class Table:
    """records.bin: the peer refreshes, alternates and acknowledges a revision."""
    name, receipt = "records.bin", "records.ack"
    HALF_MS, REFRESH_MS = 333, 1000

    @classmethod
    def pack(cls, revision, records, phase):
        body = struct.pack("<IHH", revision, cls.HALF_MS, cls.REFRESH_MS)
        for number, payloads in sorted(records.items()):
            body += struct.pack("<HBB", number, len(payloads[0]) + 1, len(payloads) - 1)
            body += b"".join(p + b"\0" for p in payloads)
        return body


class Levels:
    """signals.bin: plain levels, so the flasher phase comes from this process."""
    name, receipt = "signals.bin", "signals.ack"

    @staticmethod
    def pack(revision, records, phase):
        return struct.pack("<IB", revision, len(records)) + b"".join(
            struct.pack("<HB", number, len(p[0]) + 1) + p[phase % len(p)] + b"\0" for number, p in records.items())


class Cluster:
    """Follow active.json and hand the newest simulated values to that run only."""

    def __init__(self, directory, publish_ms=150):
        self.vehicle = viewer.Vehicle(directory)
        self.linux = directory.parent
        self.period, self.slow_period = publish_ms / 1000, 2.0
        self.owner = self.root = self.state = self.channel = None
        self.keys = deque(maxlen=4)
        self.waiting, self.acked = None, deque(maxlen=200)
        self.due = self.record_due = self.slow_due = self.look = 0
        self.revision, self.records, self.slow = 0, {}, {}
        self.latches, self.offset, self.tail = deque(maxlen=600), 0, b""

    def follow(self):
        if time.monotonic() < self.look:
            return
        self.look = time.monotonic() + 0.5
        try:
            owner = json.loads(viewer.read_private(self.linux / "active.json", 4096))
            if not isinstance(owner, dict) or type(owner.get("pid")) is not int or owner["pid"] < 1:
                raise ValueError("Invalid run owner")
            if not isinstance(owner.get("run"), str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", owner["run"]):
                raise ValueError("Invalid run name")
            os.kill(owner["pid"], 0)
        except (OSError, ValueError, OverflowError):
            owner = None
        if owner == self.owner:
            return
        self.owner, self.root, self.channel = owner, None, None
        self.records, self.slow, self.offset, self.tail = {}, {}, 0, b""
        self.latches.clear()
        self.keys.clear()
        self.waiting = None
        self.acked.clear()
        self.due = self.record_due = self.slow_due = 0
        if not owner:
            return
        try:
            root, run = Path(owner["root"]), self.linux / "runs" / owner["run"]
            # A lab cell embeds the canonical project path in active.json.
            if root.parent == RUNS / owner["run"]:
                root = run / root.name
            if root.parent != run or root.resolve(strict=True) != root:
                raise ValueError("Unexpected run folder")
            args = json.loads((run / "experiment.json").read_bytes())["args"]
            if not isinstance(args, dict):
                raise ValueError("Invalid experiment arguments")
            self.root = root
            self.channel = (Table if args.get("records") == "True"
                            else Levels if args.get("signals") == "True" else None)
            if self.channel:
                self.revision = 0
                with suppress(OSError, struct.error):
                    self.revision = struct.unpack_from("<I", (root / self.channel.name).read_bytes())[0]
        except (OSError, ValueError, KeyError, TypeError):
            self.owner = None  # The runner may still be writing its files.

    def deliver(self, car, lamps, now):
        """Called every tick. One instrument command at a time, records on their own channel."""
        self.follow()
        state = self.vehicle.status()
        if self.state and (not state or self.state["instance"] != state["instance"]):
            self.keys.clear()
            self.waiting = None
            self.acked.clear()
        self.state = state
        stamp = now_us()
        events = []
        if state:
            if self.waiting and self.waiting["seq"] == state["seq"]:
                issued, self.waiting = self.waiting, None
                matched = all(state.get(key) == value for key, value in issued["target"].items())
                delay = stamp - issued["issued_us"]
                events.append(dict(action="observation", observed_us=stamp, matched=matched, **issued))
                if matched:
                    self.acked.append((stamp, delay))
            request = self._instruments(state, car, now, stamp)
            if request:
                events.append(dict(action="request", **request))
        if self.root and self.channel:
            self._send_records(car, lamps, now)
        return events

    def _instruments(self, state, car, now, stamp):
        if "pending" in state and not state["expired"]:
            return
        values = instruments(car)
        if not state.get("mfl"):
            self.keys.clear()
        if self.keys:
            values = dict(speed_kmh=state["speed_kmh"], tach_rpm=state["tach_rpm"], key=self.keys[0])
        elif now < self.due or all(state[k] == v for k, v in values.items()):
            return
        seq = self.vehicle.send(dict(instance=state["instance"], seq=state["seq"], **values))
        if seq is not None:
            if "key" in values:
                self.keys.popleft()
            self.waiting = dict(seq=seq, issued_us=stamp, target=values)
            self.due = now + self.period
            return self.waiting

    def _send_records(self, car, lamps, now):
        if now >= self.slow_due:
            self.slow, self.slow_due = slow_records(car), now + self.slow_period
        records = {**self.slow, **fast_records(car, lamps)}
        phase = int(now / (Table.HALF_MS / 1000)) % 2 if self.channel is Levels else 0
        wanted = records, phase
        if wanted == self.records or now < self.record_due:
            return
        self.revision += 1
        try:
            atomic(self.root / self.channel.name, self.channel.pack(self.revision, records, phase))
            (self.root / self.channel.name).chmod(0o600)
        except OSError:
            self.look = 0  # The run ended between two polls.
            return
        self.records, self.record_due = wanted, now + 0.1

    def count(self):
        """New A1 latches of the emulated display since the last call, from the device log."""
        if not self.root:
            return
        with suppress(OSError):
            with (self.root / "qemu.log").open("rb") as log:
                size = log.seek(0, os.SEEK_END)
                log.seek(max(self.offset, size - 2**20))
                block = self.tail + log.read()
            self.offset = size
            *lines, self.tail = block.split(b"\n")
            for line in lines:
                if line.startswith(b"APL present") and b"different=0 " not in line:
                    if found := re.search(rb"\bus=(\d+)", line):
                        self.latches.append(int(found[1]))

    def rate(self, window_us=5_000_000):
        now = now_us()
        return round(sum(us > now - window_us for us in self.latches) / (window_us / 1e6), 1)

    def public(self):
        waits = sorted(wait for stamp, wait in self.acked if stamp > now_us() - 10_000_000)
        return dict(run=self.owner and self.owner["run"], input=bool(self.state),
                    keys=bool(self.state and self.state.get("mfl")),
                    channel=self.channel and self.channel.name, a1_fps=self.rate(),
                    ack_ms=round(waits[len(waits) // 2] / 1000) if waits else None)


# Picture ------------------------------------------------------------------------

TILE = 40
SHAPE = (viewer.HEIGHT // TILE, TILE, viewer.WIDTH // TILE, TILE)
IN_MOVED_TO, IN_DELETE = 0x80, 0x200


class UnpairedFrame(ValueError):
    """The two independent file replacements have not produced a matching pair."""


class Plane:
    """The latest verified A1 publication. Tile protocol and inotify wake-up follow the J22 dashboard."""

    def __init__(self, directory):
        self.directory = directory
        self.frames = viewer.Frames(directory)
        self.key = self.pixels = None
        self.instance, self.holding = None, False
        self.state, self.published = "waiting", deque(maxlen=400)
        self.changed = asyncio.Condition()

    def counters(self):
        return {}

    def load(self):
        for _ in range(3):
            key = self.frames.metadata()
            if self.key and key[3] == self.key[3]:
                pixels = self.pixels
                break
            data = viewer.read_private(self.directory / "current.bgrx", viewer.FRAME_BYTES)
            if len(data) != viewer.FRAME_BYTES:
                raise ValueError("Invalid A1 frame size")
            if hashlib.sha256(data).hexdigest() == key[3]:
                pixels = np.frombuffer(data, "<u4").reshape(SHAPE)
                break
        else:
            raise UnpairedFrame("Frame and metadata differ")
        if key != self.key:
            vehicle = viewer.Vehicle(self.directory).status()
            self.instance = vehicle and vehicle["instance"]
        return key, pixels

    def same_display(self):
        # A rejected snapshot clears both files. On shutdown the runner also
        # removes the vehicle instance before clearing the final publication.
        cluster = Cluster(self.directory)
        cluster.follow()
        vehicle = cluster.vehicle.status()
        if not cluster.root or not vehicle or vehicle["instance"] != self.instance:
            return False
        try:
            scan = board.display_sample(cluster.root)
        except OSError:
            return False
        return bool(scan and scan["frame"] >= self.key[1] and scan["mode"] == "pixels"
                    and not scan["blockedMask"] and scan.get("planeEnables") == ["A1"])

    async def refresh(self):
        key = pixels = None
        try:
            key, pixels = await asyncio.to_thread(self.load)
            state = "live"
        except (FileNotFoundError, UnpairedFrame) as error:
            state = "waiting" if isinstance(error, FileNotFoundError) else "error"
            if (self.key and self.key[4] == "A1" and self.instance
                    and await asyncio.to_thread(self.same_display)):
                if 0 <= now_us() - self.key[2] <= viewer.MAX_AGE_US:
                    # Keep the verified image without refreshing its timestamp or FPS.
                    self.holding = True
                    return
                state = "stale"
        except TimeoutError:
            state = "stale"
        except (OSError, ValueError):
            state = "error"
        self.holding = False
        await self.update(state, key, pixels)

    async def update(self, state, key=None, pixels=None):
        if (state, key) == (self.state, self.key):
            return
        async with self.changed:
            if key and (not self.key or key[1] != self.key[1]):
                self.published.append(now_us())
            self.state, self.key, self.pixels = state, key, pixels
            self.changed.notify_all()

    async def watch(self):
        """Wake on the producer's rename. The one-second check only detects silence."""
        self.directory.mkdir(mode=0o700, exist_ok=True)
        viewer.private_directory(self.directory)
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0 or libc.inotify_add_watch(fd, os.fsencode(self.directory), IN_MOVED_TO | IN_DELETE) < 0:
            raise OSError(ctypes.get_errno(), "Cannot watch the A1 directory")
        loop, wake = asyncio.get_running_loop(), asyncio.Event()

        def renamed():
            with suppress(BlockingIOError):
                events = os.read(fd, 65536)
                if b"current.json" in events or (self.holding and b"vehicle.json" in events):
                    wake.set()

        loop.add_reader(fd, renamed)
        try:
            while True:
                await self.refresh()
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), 1)
                wake.clear()
        finally:
            loop.remove_reader(fd)
            os.close(fd)
