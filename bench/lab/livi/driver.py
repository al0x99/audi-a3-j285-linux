"""One local road.py control connection for the host coordinator, outside LIVI."""

import asyncio
from contextlib import ExitStack, suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import stat
import threading
import time

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed


LEASE_NS = 450_000_000
FRESH_US = 500_000
HOLD = dict(throttle=0.0, brake=0.4, steer=0.0)
SOCKET = "driver.sock"


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _encode(data):
    return (json.dumps(data, allow_nan=False, separators=(",", ":")) + "\n").encode()


def _unique(items):
    obj = dict(items)
    _require(len(obj) == len(items), "Duplicate field")
    return obj


def _number(value, low=0, high=1):
    return type(value) in (float, int) and low <= value <= high


def _private(directory):
    path = Path(directory).absolute()
    owner = path.stat()
    _require(path.resolve() == path and stat.S_ISDIR(owner.st_mode) and owner.st_uid == os.getuid()
             and not owner.st_mode & 0o077, "Expected a private host directory")
    return path


def _unlink_socket(path, owned):
    with suppress(FileNotFoundError):
        if os.path.samestat(owned, path.lstat()):
            path.unlink()


def ask(request, row, directory, timeout=1.0):
    """Same command bodies as session.ask. Dashboard supplies the scenario ID.

    The host chooses row and directory. Neither comes from HTTP content.
    """
    path = _private(directory) / SOCKET
    owner = path.lstat()
    _require(stat.S_ISSOCK(owner.st_mode) and owner.st_uid == os.getuid() and not owner.st_mode & 0o077,
             "Expected a private host socket")
    _require(type(request) is dict, "Expected a command")
    sent = time.monotonic_ns()
    if request.get("op") == "drive" and "scenario_id" not in request:
        # A local one-shot CLI command has no previously displayed scenario ID.
        state = ask({"op": "status"}, row, directory, timeout)
        request = dict(request, scenario_id=state["scenario_id"])
    packet = _encode(dict(road_run=row["road_run"], drive=row["drive"], sent_ns=sent, request=request))
    _require(len(packet) <= 4096, "Request too large")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(timeout)
        client.connect(str(path))
        client.sendall(packet)
        with client.makefile("rb") as stream:
            response = json.loads(stream.readline(8192))
    _require(response.get("ok") is True, response.get("error", "Command rejected"))
    _require(response["road_run"] == row["road_run"] and response["drive"] == row["drive"],
             "Wrong driver reply")
    return response


def _plan(req, row, scenario, scenario_id):
    """Validate an entire request before building any road protocol messages."""
    src, car = row["inputs"], row["car"]
    speed, current = car["speed_kmh"], car["selector"]
    if req["op"] == "scenario":
        _require(req.keys() <= {"op", "name", "seconds"} and req["name"] in ("manual", "park")
                 and _number(req.get("seconds", 0), 0, 7200), "Expected manual or park")
        _require(speed <= .2, "Stop before changing scenario")
        controls = dict(HOLD, selector="P", lights="low", blink=None)
        if req["name"] == "manual" and car["engine"] == "off":
            controls["ignition"] = "start"
    else:
        _require(req["op"] == "drive" and req.keys() == {"op", "controls", "scenario_id"}
                 and scenario == "manual" and type(req["scenario_id"]) is int
                 and req["scenario_id"] == scenario_id, "Expected the current manual scenario")
        controls = req["controls"]
        _require(type(controls) is dict and controls and
                 controls.keys() <= HOLD.keys() | {"selector", "ignition", "lights", "blink", "night"},
                 "Unknown manual control")

    pedals = {key: controls.get(key, src[key]) for key in HOLD}
    if "brake" in controls and "throttle" not in controls and controls["brake"]:
        pedals["throttle"] = 0.0
    if "throttle" in controls and "brake" not in controls and controls["throttle"]:
        pedals["brake"] = 0.0
    _require(_number(pedals["throttle"]) and _number(pedals["brake"]) and _number(pedals["steer"], -1)
             and not (pedals["throttle"] and pedals["brake"]), "Invalid pedals")
    held = pedals["brake"] >= .1
    gear = controls.get("selector", current)
    key = controls.get("ignition")
    _require(gear in ("P", "R", "N", "D", "S") and ("ignition" not in controls
             or key in ("on", "off", "start")), "Invalid selector or ignition")
    _require(type(controls.get("night", False)) is bool
             and controls.get("lights", "off") in ("off", "parking", "low")
             and controls.get("blink") in (None, "left", "right"), "Invalid lamps")
    if gear != current:
        _require(key != "off" and (car["ignition"] or key in ("on", "start"))
                 and (current != "P" or held), "Selector requires ignition and brake")
        _require(speed <= .2 or gear == "N" or {gear, current} <= {"D", "S"},
                 "Stop before changing direction")
    if key == "off":
        _require(speed <= .2 and not pedals["throttle"] and controls.get("selector", "P") == "P",
                 "Stop before switching off")
    start = key == "start" and car["engine"] == "off"
    if start:
        _require(held and current in ("P", "N") and car["fuel_l"] > 0, "Start requires brake in P or N")
    if key == "start":
        _require(car["engine"] != "stopped", "Engine is in auto stop")
    toggle = start or (key == "on" and not car["ignition"]) or (key == "off" and car["ignition"])
    if toggle and not start and car["engine"] == "off":
        _require(not held, "Ignition toggle would start the engine")

    commands, expected = [], {}
    if controls.keys() & HOLD.keys():
        commands.append(dict(type="pedals", device="livi-host", changed=True, **pedals))
        expected["inputs"] = pedals
    if toggle:
        commands.append(dict(type="command", name="ignition", value=None))
        expected["ignition"] = key != "off"
        if start:
            expected["started"] = True
    if gear != current:
        commands.append(dict(type="command", name="selector", value=gear))
        expected["selector"] = gear
    if "night" in controls:
        # Send both selections in one message so a model tick cannot split them.
        lighting = {k: controls[k] for k in ("night", "lights") if k in controls}
        commands.append(dict(type="command", name="lighting", value=lighting))
        expected.update(lighting)
    elif "lights" in controls and controls["lights"] != row["lamps"]["lights"]:
        commands.append(dict(type="command", name="lights", value=controls["lights"]))
        expected["lights"] = controls["lights"]
    if "blink" in controls and controls["blink"] != row["blink"]:
        commands.append(dict(type="command", name="blink", value=controls["blink"] or row["blink"]))
        expected["blink"] = controls["blink"]
    return commands, expected


def _matches(row, expected, last_input):
    car = row["car"]
    actual = dict(inputs=row["inputs"], blink=row["blink"], lights=row["lamps"]["lights"],
                  ignition=car["ignition"], selector=car["selector"], started=car["engine"] != "off")
    if "night" in expected:
        weather = row["world"].get("weather")
        if type(weather) is not dict or type(weather.get("night")) is not bool:
            return False
        actual["night"] = weather["night"]
    return (("inputs" not in expected or row["input_id"] > last_input)
            and all(actual[k] == value for k, value in expected.items()))


class Driver:
    """Keep /drive open in a dedicated host loop. Never reconnect an established drive."""

    def __init__(self, root, directory, *, port=3861, offline=False):
        self.root, self.directory = Path(root).absolute(), _private(directory)
        _require(type(port) is int and 3000 <= port <= 65535 and type(offline) is bool,
                 "Invalid loopback configuration")
        _require((offline and port != 3861) or (not offline and port == 3861
                 and re.fullmatch(r"L[0-9]{3,5}", self.root.name)), "Unexpected road endpoint")
        self.port, self.offline = port, offline
        self.run = None if offline else self.root.name
        self.drive = self.error = self.state = None
        self.scenario, self.scenario_id = "park", 1
        self._stop, self._ready = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._worker, name="road-host")
        self._due = self._last_request = self._braked = 0
        self._busy = False

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._stop.set()
        self._thread.join(timeout=4)
        if self._thread.is_alive():
            raise RuntimeError("Driver failed to stop")

    def check(self):
        if self.error is not None:
            raise RuntimeError(f"Road driver stopped: {self.error}") from self.error
        if not self._thread.is_alive():
            raise RuntimeError("Road driver closed")

    def wait_ready(self, process=None, timeout=1200):
        end = time.monotonic() + timeout
        while not self._ready.wait(.1):
            self.check()
            if process is not None and process.poll() is not None:
                raise RuntimeError("Cockpit exited before road startup")
            if time.monotonic() >= end:
                raise TimeoutError("No matching road state")
        self.check()
        return self.drive

    def _worker(self):
        try:
            asyncio.run(self._run())
        except Exception as exc:
            self.error = exc
        finally:
            self._ready.set()

    def _event(self, event, **fields):
        self._events.write(_encode(dict(event=event, ns=time.monotonic_ns(), road_run=self.run,
                                        drive=self.drive, scenario_id=self.scenario_id, **fields)))

    async def _run(self):
        with ExitStack() as stack:
            self._stack = stack
            for name in ("receipts", "events"):
                path = self.directory / f"driver-{name}.jsonl"
                stream = open(path, "xb", buffering=0, opener=lambda p, flags: os.open(p, flags, 0o600))
                setattr(self, "_" + name, stack.enter_context(stream))
            self._changed, self._tx = asyncio.Event(), asyncio.Lock()
            endpoint = f"127.0.0.1:{self.port}"
            while not self._stop.is_set():
                drives = self.root / "drives"
                if drives.is_dir():
                    _require(not any(drives.glob("*/drive.jsonl")), "Expected an unopened drive")
                    wire = socket.socket(socket.AF_INET)
                    wire.setblocking(False)
                    self._opened = time.monotonic_ns() // 1000
                    try:
                        await asyncio.wait_for(asyncio.get_running_loop().sock_connect(
                            wire, ("127.0.0.1", self.port)), 1)
                    except ConnectionRefusedError:
                        wire.close()
                    except OSError:
                        wire.close()
                        raise
                    else:
                        stack.callback(wire.close)
                        break
                await asyncio.sleep(.1)
            else:
                return
            async with connect(f"ws://{endpoint}/drive", sock=wire, proxy=None,
                               origin=f"http://{endpoint}", compression=None, max_size=6 << 20,
                               ping_interval=None, open_timeout=1, close_timeout=.4) as ws:
                self._ws = ws
                path = self.directory / SOCKET
                listener = stack.enter_context(socket.socket(socket.AF_UNIX))
                listener.bind(str(path))
                stack.callback(_unlink_socket, path, path.lstat())
                path.chmod(0o600)
                async with await asyncio.start_unix_server(self._client, sock=listener, limit=4096):
                    try:
                        await self._receive()
                    finally:
                        self._stop.set()
                        with suppress(OSError, ConnectionClosed, TimeoutError):
                            await self._brake("close")
                        self._event("closed")

    def _pin(self, drive):
        _require(type(drive) is str and re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", drive), "Invalid drive ID")
        utc = datetime.strptime(drive, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
        path = self.root / "drives" / drive / "drive.jsonl"
        _require(path.resolve(strict=True) == path and path.is_file(), "Unexpected drive file")
        self._log = self._stack.enter_context(path.open("rb"))
        start = json.loads(self._log.readline(65537))
        _require(start["type"] == "start" and start["source"] == "SIMULATED" and start["format"] == 1
                 and start["transport"] == ("offline" if self.offline else "file")
                 and start["model_name"] == "car" and start["step_ms"] == 25
                 and start["offline"] is self.offline and datetime.fromisoformat(start["utc"]) == utc
                 and self._opened <= start["us"] <= time.monotonic_ns() // 1000, "Wrong drive header")
        self.drive = drive

    def _accept(self, row, now):
        link = row["link"]
        if not self.drive and link is None:
            return
        _require(type(link) is dict and link["offline"] is self.offline
                 and link["transport"] == ("offline" if self.offline else "file"), "Wrong road mode")
        if not self.drive and not self.offline and link["run"] is None:
            return
        _require(link["run"] == self.run, "Wrong road run")
        if not self.drive:
            self._pin(link["drive"])
        _require(link["drive"] == self.drive and row["world"]["source"] == "SIMULATED"
                 and row.get("source", "SIMULATED") == row["car"].get("source", "SIMULATED") == "SIMULATED",
                 "Road identity changed")
        prev = self.state or dict(tick=0, host_us=self._opened, input_id=0)
        _require(all(type(row[k]) is int for k in ("tick", "host_us", "input_id"))
                 and row["tick"] > prev["tick"] and row["input_id"] >= prev["input_id"]
                 and prev["host_us"] < row["host_us"] <= now
                 and row["car"]["t_ms"] == 25 * row["tick"], "Invalid road clock")
        _require(os.path.samestat(os.fstat(self._log.fileno()), os.lstat(self._log.name)), "Replaced drive")
        while True:
            raw = self._log.readline(65537)
            _require(raw.endswith(b"\n"), "Unrecorded road state")
            logged = json.loads(raw)
            _require(logged["type"] not in ("start", "end"), "Closed drive")
            if logged["type"] == "state" and logged["tick"] >= row["tick"]:
                break
        # road.py adds three counters/fields to the file outside the wire state.
        car = {k: v for k, v in logged["car"].items() if k not in ("level_percent", "trips", "next_gear")}
        fields = ("tick", "input_id", "host_us", "inputs", "lamps", "blink", "world", "trip")
        _require(row["car"] == car and all(row[k] == logged[k] for k in fields), "Road state mismatch")
        self.state = row
        age = now - row["host_us"]
        if age > FRESH_US:
            return
        self._receipts.write(_encode(dict(receiver="host", source="SIMULATED", road_run=self.run,
                                          drive=self.drive, tick=row["tick"], input_id=row["input_id"],
                                          host_us=row["host_us"], received_us=now, age_us=age)))
        self._changed.set()
        self._ready.set()

    async def _receive(self):
        while not self._stop.is_set():
            now = time.monotonic_ns()
            delay = .1
            if self._due:
                stale = (self.state["host_us"] + FRESH_US) * 1000
                if now >= min(stale, self._due):
                    await self._brake("pedal_timeout" if self._due <= stale else "stale")
                else:
                    delay = min(delay, (min(stale, self._due) - now) / 1e9)
            try:
                raw = await asyncio.wait_for(self._ws.recv(), delay)
            except TimeoutError:
                continue
            if isinstance(raw, bytes):  # Leave the image channel idle. No draw or frame acknowledgements.
                continue
            row = json.loads(raw, object_pairs_hook=_unique)
            if row["type"] == "state":
                try:
                    self._accept(row, time.monotonic_ns() // 1000)
                except Exception:
                    self._due = 0  # Never send commands to an unverified replacement.
                    raise

    async def _send(self, commands):
        async with asyncio.timeout(.08):
            for item in commands:
                await self._ws.send(_encode(item).decode())

    async def _brake(self, reason, *, force=False):
        async with self._tx:
            if not force and not self._due:
                return
            deadline, self._due = self._due, 0
            self._braked = self._last_request = time.monotonic_ns()
            self._hold = dict(HOLD, brake=max(HOLD["brake"], self.state["inputs"]["brake"]))
            await self._send([dict(type="pedals", device="livi-host", changed=True, **self._hold)])
            self._event(reason, deadline_ns=deadline)

    async def _command(self, packet):
        _require(type(packet) is dict and packet.keys() == {"request", "road_run", "drive", "sent_ns"}
                 and self._ready.is_set() and not self._stop.is_set() and packet["road_run"] == self.run
                 and packet["drive"] == self.drive, "Wrong driving session")
        req, sent = packet["request"], packet["sent_ns"]
        _require(type(req) is dict and type(sent) is int and 0 <= time.monotonic_ns() - sent <= 350_000_000,
                 "Expired command")
        if self._due and time.monotonic_ns() >= self._due:
            await self._brake("pedal_timeout")
        if req == {"op": "status"}:
            return self._reply("status")
        _require(not self._busy and sent > self._last_request, "Busy or superseded command")
        self._busy = True
        try:
            async with self._tx:
                row = self.state
                _require(time.monotonic_ns() // 1000 - row["host_us"] <= FRESH_US
                         and sent > self._last_request and not self._stop.is_set(), "Stale road")
                if row["host_us"] * 1000 < self._braked:
                    row = dict(row, inputs=self._hold)
                commands, expected = _plan(req, row, self.scenario, self.scenario_id)
                if "inputs" in expected:
                    pedals = expected["inputs"]
                    if pedals["throttle"] and "throttle" not in req.get("controls", {}):
                        _require(self._due > time.monotonic_ns(), "Expired throttle")
                    else:
                        active = pedals["throttle"] or pedals["steer"] or pedals["brake"] < .4
                        self._due = sent + LEASE_NS if active else 0
                self._last_request = sent
                issued = time.monotonic_ns() // 1000
                await self._send(commands)
            async with asyncio.timeout(.32):
                while self.state["host_us"] < issued or not _matches(self.state, expected, row["input_id"]):
                    self._changed.clear()
                    await self._changed.wait()
            if req["op"] == "scenario":
                self.scenario, self.scenario_id = req["name"], self.scenario_id + 1
                reply = self._reply("scenario", name=self.scenario, seconds=req.get("seconds", 0))
            else:
                reply = self._reply("pedals", data=req["controls"])
            self._event("observed", op=req["op"], tick=reply["tick"], input_id=reply["input_id"])
            return reply
        except TimeoutError:
            # The model didn't confirm the whole request. Don't retry a toggle.
            if self._braked < sent and not self._stop.is_set():
                await self._brake("unconfirmed", force=True)
            raise
        finally:
            self._busy = False

    def _reply(self, event, **fields):
        state = self.state
        return dict(ok=True, event=event, ns=time.monotonic_ns(), scenario=self.scenario,
                    scenario_id=self.scenario_id, source="SIMULATED", road_run=self.run,
                    drive=self.drive, tick=state["tick"], input_id=state["input_id"],
                    host_us=state["host_us"], armed=bool(self._due),
                    fresh=time.monotonic_ns() // 1000 - state["host_us"] <= FRESH_US, **fields)

    async def _client(self, reader, writer):
        packet = None
        try:
            try:
                raw = await asyncio.wait_for(reader.readline(), .25)
                _require(raw.endswith(b"\n") and len(raw) <= 4096, "Invalid command packet")
                packet = json.loads(raw, object_pairs_hook=_unique)
                reply = await self._command(packet)
            except (KeyError, ValueError, TypeError, RecursionError, TimeoutError) as exc:
                reply = dict(ok=False, error=str(exc) if type(exc) is ValueError else type(exc).__name__)
            writer.write(_encode(reply))
            await asyncio.wait_for(writer.drain(), .1)
        except (OSError, TimeoutError, ConnectionClosed):
            if isinstance(packet, dict) and packet.get("sent_ns") == self._last_request:
                with suppress(OSError, ConnectionClosed, TimeoutError):
                    await self._brake("client_error")
        finally:
            writer.close()
