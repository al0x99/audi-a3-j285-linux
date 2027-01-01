"""Deterministic network of SIMULATED control units. No I/O, threads or wall clock.

A unit senses named controls of the simulated car, reads the last frame of the
units it declares, and publishes one JSON-ready dict. Time is integer
milliseconds on a 25 ms grid. A frame goes out on every change and at least
once per CYCLE_MS. It reaches a reader over a shared bus, or through J533.
Reading an absent, expired or unreachable frame returns None, never zero.
"""
from collections import deque
from dataclasses import dataclass
from graphlib import TopologicalSorter

from ..dynamics import STEP_MS
from ..ecu import TTL_MS


# Lab choices, not measured vehicle timing.
CYCLE_MS = 100
BOOT_MS = 300
QUEUE = 32
GATEWAY = "J533"
# Simplified from ECU_MATRIX.md. A LIN or A2B branch ends at its master unit.
BUSES = ("propulsion", "chassis", "comfort", "assistance", "ethernet", "lin_wheel", "lin_body", "a2b")
FAULTS = {"unit": ("missing", "stale"), "bus": ("off",), "control": ("invalid",)}


@dataclass(frozen=True, slots=True)
class Frame:
    unit: str
    seq: int
    t_ms: int
    data: dict


class Unit:
    """Subclass with the class attributes below, then implement step.

    controls maps each sensed name to (initial value, validator). A name has
    one owner and may be sensed by others through senses. reads declares the
    units whose frames step may use. reset must drop everything learned.
    """

    name = title = ""
    buses: tuple[str, ...] = ()
    reads: tuple[str, ...] = ()
    controls: dict = {}
    senses: tuple[str, ...] = ()

    def reset(self) -> None:
        pass

    def step(self, now: int, car: "Senses", frames: "Inbox") -> dict:
        raise NotImplementedError


class Senses:
    """Declared controls only. A control under an invalid fault reads None."""

    def __init__(self, network, unit):
        self._network = network
        self._allowed = {*unit.controls, *unit.senses}

    def __getitem__(self, name):
        if name not in self._allowed:
            raise KeyError(f"Undeclared control: {name}")
        return None if self._network.faults.get(name) else self._network.values[name]

    @property
    def plant(self):
        """Simulated physical quantities, see models.Plant."""
        return self._network.plant.sample


class Inbox:
    """Bounded queue of one reader, drained at each of its steps."""

    def __init__(self, reads):
        self.queue = deque(maxlen=QUEUE)
        self.last = {}
        self.dropped = 0
        self._reads = reads
        self._now = 0

    def put(self, frame):
        self.dropped += len(self.queue) == QUEUE
        self.queue.append(frame)

    def drain(self, now):
        self._now = now
        while self.queue:
            frame = self.queue.popleft()
            self.last[frame.unit] = frame

    def fresh(self, unit):
        if unit not in self._reads:
            raise KeyError(f"Undeclared dependency: {unit}")
        frame = self.last.get(unit)
        return None if frame is None or self._now - frame.t_ms > TTL_MS else frame

    def get(self, unit, key):
        frame = self.fresh(unit)
        return None if frame is None else frame.data.get(key)

    def missing(self):
        return [unit for unit in self._reads if self.fresh(unit) is None]


def registry(classes) -> dict:
    """Instantiate units in dependency order. Reject any implicit producer."""
    units, owners = {}, {}
    for cls in classes:
        unit = cls()
        if not unit.name or unit.name in units:
            raise ValueError(f"Missing or duplicate unit: {unit.name}")
        if not unit.buses or not set(unit.buses) <= set(BUSES):
            raise ValueError(f"Unknown bus of {unit.name}")
        for name in unit.controls:
            if name in owners or name in BUSES:
                raise ValueError(f"Control with two owners: {name}")
            owners[name] = unit.name
        units[unit.name] = unit
    for unit in units.values():
        unknown = set(unit.reads) - units.keys() | set(unit.senses) - owners.keys()
        if unknown or len(set(unit.reads)) != len(unit.reads):
            raise ValueError(f"Unknown or repeated input of {unit.name}: {sorted(unknown)}")
    order = TopologicalSorter({unit.name: unit.reads for unit in units.values()}).static_order()
    return {name: units[name] for name in order}


class Network:
    """One run. command keeps the signature and names of lab.ecu.EcuState.

    Extra names: power (bool), fault and clear. A fault target is a unit, a
    bus or a control. Faults act on traffic, the simulated car keeps moving.
    """

    def __init__(self, classes, plant, *, powered=True):
        self.units = registry(classes)
        self.plant = plant
        self.t_ms = self.revision = 0
        self.faults = {}
        self.values, self._valid = {}, {}
        for unit in self.units.values():
            for name, (value, check) in unit.controls.items():
                self.values[name], self._valid[name] = value, check
        self._senses = {name: Senses(self, unit) for name, unit in self.units.items()}
        self.powered = False
        if not powered:
            self.values["ignition"] = False
        self._power(powered, boot_ms=0)

    def _start(self, name, boot_ms):
        self.units[name].reset()
        self._ready_ms[name] = self.t_ms + boot_ms
        self._inbox[name] = Inbox(self.units[name].reads)
        self._sent.pop(name, None)

    def _power(self, on, boot_ms=BOOT_MS):
        if on == self.powered and self.t_ms:
            return
        self.powered = on
        self._ready_ms, self._inbox, self._sent, self._seq = {}, {}, {}, dict.fromkeys(self.units, 0)
        self._lost = dict.fromkeys(self.units, 0)
        if not on:
            self.values["ignition"] = False
        for name in self.units:
            self._start(name, boot_ms)
        self._cycle()

    def _up(self, bus):
        return bus not in self.faults

    def _live(self, name):
        return self.powered and self.t_ms >= self._ready_ms[name] and self.faults.get(name) != "missing"

    def route(self, source, target):
        """Return the relays from source to target, or None. No replay or buffering in between."""
        a, b = self.units[source].buses, self.units[target].buses
        if any(self._up(bus) for bus in a if bus in b):
            return ()
        if GATEWAY not in self.units or not self._live(GATEWAY) or self.faults.get(GATEWAY):
            return None
        hub = self.units[GATEWAY].buses
        if all(any(self._up(bus) and bus in hub for bus in side) for side in (a, b)):
            return (GATEWAY,)
        return None

    def state(self, name) -> str:
        """off, booting, missing, stale, bus_off, degraded or ready."""
        if not self.powered:
            return "off"
        if self.faults.get(name):
            return self.faults[name]
        if not self._live(name):
            return "booting"
        if not any(self._up(bus) for bus in self.units[name].buses):
            return "bus_off"
        return "degraded" if self._inbox[name].missing() else "ready"

    def _send(self, name, data):
        previous = self._sent.get(name)
        if previous and previous.data == data and self.t_ms - previous.t_ms < CYCLE_MS:
            return
        self._seq[name] += 1
        self._deliver(Frame(name, self._seq[name], self.t_ms, data))

    def _deliver(self, frame):
        self._sent[frame.unit] = frame
        for reader in self.units.values():
            if frame.unit in reader.reads:
                if self._live(reader.name) and self.route(frame.unit, reader.name) is not None:
                    self._inbox[reader.name].put(frame)
                else:
                    self._lost[frame.unit] += 1

    def _cycle(self):
        for name, unit in self.units.items():
            if not self._live(name):
                continue
            if self.faults.get(name) == "stale":
                # The unit hangs and its controller repeats the last frame.
                if name in self._sent and self.t_ms % CYCLE_MS == 0:
                    self._deliver(self._sent[name])
                continue
            box = self._inbox[name]
            box.drain(self.t_ms)
            self._send(name, unit.step(self.t_ms, self._senses[name], box))

    def advance(self, until_ms: int) -> None:
        if type(until_ms) is not int or until_ms < self.t_ms or until_ms % STEP_MS:
            raise ValueError(f"Expected nondecreasing multiples of {STEP_MS} ms")
        while self.t_ms < until_ms:
            dt = min(until_ms, self.t_ms // CYCLE_MS * CYCLE_MS + CYCLE_MS) - self.t_ms
            self.plant.advance(dt, self.values, {n: f.data for n, f in self._sent.items() if self._live(n)})
            self.t_ms += dt
            self._cycle()

    def _fault(self, target, kind):
        group = ("unit" if target in self.units else "bus" if target in BUSES
                 else "control" if target in self.values else None)
        if group is None or kind not in FAULTS[group]:
            raise ValueError(f"Unknown fault: {target}={kind}")
        self.faults[target] = kind

    def _clear(self, target):
        kind = self.faults.pop(target, None)
        if kind is None:
            raise ValueError(f"No active fault: {target}")
        if kind == "missing":
            self._start(target, BOOT_MS)

    def command(self, t_ms: int, name: str, value=None) -> dict:
        """Advance to t_ms, apply one command and return the new snapshot."""
        if name in self.values:
            if not self._valid[name](value):
                raise ValueError(f"Invalid value for {name}")
        elif name == "power" and type(value) is not bool or name in ("tick", "zero") and value is not None:
            raise ValueError(f"Invalid value for {name}")
        elif name == "vehicle":
            self.plant.check(value)
        elif name == "fault" and not (isinstance(value, tuple) and len(value) == 2):
            raise ValueError("Expected a fault target and kind")
        elif name not in ("power", "tick", "zero", "fault", "clear"):
            raise ValueError(f"Unknown control: {name}")
        self.advance(t_ms)
        self.revision += 1
        if name in self.values:
            self.values[name] = value
        elif name == "power":
            self._power(value)
        elif name == "fault":
            self._fault(*value)
        elif name == "clear":
            self._clear(value)
        elif name in ("vehicle", "zero"):
            self.plant.prescribe(value)
            if value:
                self.values["ignition"] = value["ignition"]
        self._cycle()
        return dict(command=name, value=value, **self.snapshot())

    def snapshot(self) -> dict:
        """Detached levels for json.dumps. Data shows what the unit last put on its bus."""
        units = {}
        for name, unit in self.units.items():
            frame, state = self._sent.get(name), self.state(name)
            box = self._inbox[name]
            units[name] = dict(
                state=state, missing=box.missing() if state == "degraded" else [],
                seq=self._seq[name], age_ms=self.t_ms - frame.t_ms if frame else None,
                queued=len(box.queue), dropped=box.dropped, lost=self._lost[name],
                data=_copy(frame.data) if frame and state in ("ready", "degraded") else None)
        return dict(source="SIMULATED", sent=False, t_ms=self.t_ms, revision=self.revision,
                    faults=dict(self.faults), units=units)


def _copy(value):
    if isinstance(value, dict):
        return {k: _copy(v) for k, v in value.items()}
    return [_copy(v) for v in value] if isinstance(value, (list, tuple)) else value
