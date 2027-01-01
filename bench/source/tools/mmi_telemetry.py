# /// script
# requires-python = ">=3.12"
# dependencies = ["websockets==17.4"]
# ///
"""Isolated PC test bench. Only the private Java guest can be an upstream."""
import asyncio
from collections import Counter
from datetime import datetime
from http.server import ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid
from zoneinfo import ZoneInfo

from mmi_web import MAP_FILES, RAMDISK, View, index_files

ROOT = Path(__file__).resolve().parents[1]
SOCKET = ROOT / ".local-mmi/telemetry/rudi.sock"
ORIGIN = "http://localhost:29734"
ADDRESS = "ws://127.0.0.1:14714"
CONFIG = {"service_registry_locators": ["rudi-ws://localhost:14714/registry"]}
# Seconds, km/h, engine oil, coolant, transmission oil, roll and pitch in degrees.
CYCLE = [(0, 0, 82, 87, 67, 0, 0), (3, 0, 82, 87, 67, 0, 0), (10, 48, 84, 89, 69, 3, 2),
         (16, 48, 86, 90, 71, 3, 2), (25, 115, 93, 94, 78, -2, -3), (34, 115, 98, 96, 82, -2, -3),
         (42, 55, 96, 94, 80, 1, -1), (51, 0, 89, 90, 74, 0, 0), (60, 0, 82, 87, 67, 0, 0)]
TICK = 0.25


def drivetrain(speed):
    """Model the seven ratios of the bench from a simulated speed in km/h."""
    gear = sum(speed >= n for n in (1, 21, 39, 59, 78, 99, 114))
    rpm = max(820, round(speed * (0, 139, 86, 59, 43, 34, 27, 21)[gear]))
    return dict(speed=speed, rpm=rpm, gear=gear)


class Drive:
    def __init__(self):
        self.mode = "cycle"
        self.trip = None
        self.elapsed = 0
        self.started = time.monotonic()

    def position(self):
        if self.mode not in ("cycle", "route"):
            return {"idle": 0, "city": 13, "road": 30, "empty": 0}[self.mode]
        delta = time.monotonic() - self.started if self.started is not None else 0
        tick = int((self.elapsed + delta) / TICK) * TICK
        return min(tick, self.trip.duration) if self.mode == "route" else tick % CYCLE[-1][0]

    def control(self, action):
        if action in ("cycle", "idle", "city", "road", "empty"):
            self.mode, self.elapsed, self.started = action, 0, time.monotonic()
        elif action == "restart" and self.mode == "route":
            self.elapsed, self.started = 0, time.monotonic()
        elif action == "pause" and self.mode in ("cycle", "route") and self.started is not None:
            self.elapsed, self.started = self.position(), None
        elif action == "resume" and self.started is None:
            self.started = time.monotonic()

    def sample(self, phase=None):
        if self.mode == "empty":
            return None
        if phase is None:
            phase = self.position()
        if self.mode == "route":
            # The road graph has no engine temperatures or inclinometer.
            # Keep those bench readings stationary instead of replaying the cycle.
            frame = self.trip.sample(phase)
            return dict(speed=frame["speed"], rpm=frame["rpm"], gear=frame["gear"],
                        oil=CYCLE[0][2], coolant=CYCLE[0][3], gearbox=CYCLE[0][4], roll=0, pitch=0,
                        rollMax=0, rollMin=0, pitchMax=0, pitchMin=0)
        for before, after in zip(CYCLE, CYCLE[1:]):
            if phase <= after[0]:
                fraction = (phase - before[0]) / (after[0] - before[0])
                speed, oil, water, gearbox, roll, pitch = (
                    round(a + (b - a) * fraction) for a, b in zip(before[1:], after[1:]))
                break
        # A linear segment reaches its extrema at the endpoints. Include the
        # current point, never a future waypoint, and reset on each new loop.
        rolls, pitches = [0, roll], [0, pitch]
        if self.mode == "cycle":
            for waypoint in CYCLE:
                if waypoint[0] > phase:
                    break
                rolls.append(waypoint[-2])
                pitches.append(waypoint[-1])
        return dict(**drivetrain(speed), oil=oil, coolant=water, gearbox=gearbox, roll=roll, pitch=pitch,
                    rollMax=max(rolls), rollMin=min(rolls), pitchMax=max(pitches), pitchMin=min(pitches))


def element(path, name, **values):
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"p3853-pc:{path}/{name}"))
    service, resource = path.rsplit("/", 1)
    return dict(name=name, id=key, uri=f"rudi:{service}$/{resource}/{key}", **values)


class BenchClock:
    """Supply the PC clock only when the guest publishes no vehicle time."""

    def __init__(self, client):
        self.client = client
        self.zone = ZoneInfo("Europe/Rome")
        self.date = element("/time/valueControls", "date")
        self.time = element("/time/valueControls", "time")
        self.setting = element("/time/timeSettings", "timeSetting", date=self.date, time=self.time)
        self.requests = {}
        self.subscriptions = {}

    def values(self):
        now = datetime.now(self.zone)
        # Like the P3853 PC clock, the HMI parses wall time via moment.utc().
        return {
            "/time/timeSettings": [dict(self.setting, utcOffset=-int(now.utcoffset().total_seconds()))],
            "/time/valueControls": [dict(self.date, dateValue=now.date().isoformat()),
                                    dict(self.time, timeValue=now.strftime("%H:%M:%SZ"))],
        }

    async def request(self, msg):
        number = msg.get("requestId")
        if msg.get("service") != "/time" or type(number) not in (str, int):
            return False
        if msg.get("type") == "abortRequest":
            self.requests.pop(number, None)
            return self.subscriptions.pop(number, None) is not None
        if (msg.get("type") != "actionRequest" or msg.get("command") != "retrieve"
                or not isinstance(msg.get("body") or {}, dict)):
            return False
        path = msg.get("path")
        if path in ("/timeSettings", "/valueControls") and len(self.requests) < 32:
            self.requests[number] = msg.get("body") or {}
        if path not in ("/valueControls/" + ref["id"] for ref in (self.date, self.time)):
            return False
        headers = {"$service-path": "/time", "$request-path": path,
                   "$request-command": "retrieve", "$client-id": "hmi", "X-MMI-Source": "Europe/Rome"}
        response = dict(type="actionResponse", requestId=number, service="/time",
                        headers=headers, statusCode=200)
        value = await self.publish(response, self.values())
        if (msg.get("body") or {}).get("autosubscribe", True) and len(self.subscriptions) < 32:
            self.subscriptions[number] = response, value
        return True

    def reply(self, msg):
        number = msg.get("requestId")
        if (msg.get("type") != "actionResponse" or msg.get("service") != "/time" or
                msg.get("statusCode") != 200 or type(number) not in (str, int) or number not in self.requests):
            return
        body = self.requests[number]
        if not body.get("autosubscribe"):
            del self.requests[number]
        path = (msg.get("headers") or {}).get("$request-path")
        if (isinstance(msg.get("body"), dict) and msg["body"].get("total") == 0
                and path in ("/timeSettings", "/valueControls")):
            _, msg["body"] = retrieve("/time", path, body, self.values())
            msg["headers"]["X-MMI-Source"] = "Europe/Rome"

    async def publish(self, response, data, previous=None):
        _, value = retrieve("/time", response["headers"]["$request-path"], {}, data)
        if value != previous:
            await self.client.send(json.dumps(dict(response, body=value)))
        return value

    async def updates(self):
        while True:
            await asyncio.sleep(1 - time.time() % 1)
            if self.subscriptions:
                data = self.values()
                for number, (response, last) in list(self.subscriptions.items()):
                    if number in self.subscriptions:
                        value = await self.publish(response, data, last)
                        if number in self.subscriptions:
                            self.subscriptions[number] = response, value


def resources(sample):
    # Vehicle Monitor waits for a drive-component result, even on a combustion-only bench.
    result = {"/displayspeed/speeds": [], "/propulsion/engines": [], "/propulsion/driveComponents": [],
              "/propulsion/valueIndications": [], "/gearbox/transmissions": [],
              "/gearbox/valueIndications": [], "/vehicletiltangle/angles": [],
              "/vehicletiltangle/valueIndications": []}
    if not sample:
        return result

    def indication(service, name, field, **units):
        path = service + "/valueIndications"
        obj = element(path, name, currentValue=sample[field], resolution=1, **units)
        result[path].append(obj)
        return {key: obj[key] for key in ("name", "id", "uri")}

    result["/displayspeed/speeds"].append(element(
        "/displayspeed/speeds", "velocityPrimary", currentValue=sample["speed"],
        unit="kmh", isDisplayActivated=True, minValue=0, maxValue=300, resolution=1))
    result["/propulsion/engines"].append(element(
        "/propulsion/engines", "combustor",
        oilTemperature=indication("/propulsion", "combustor_oilTemperature", "oil", unitTemperature="C"),
        coolantTemperature=indication("/propulsion", "combustor_coolantTemperature", "coolant", unitTemperature="C"),
        engineSpeed=indication("/propulsion", "combustor_engineSpeed", "rpm", unitRevolution="rpm")))
    # The P3853 client uses two transmission names and spells this field oilTemperatur.
    result["/gearbox/transmissions"].extend([
        element("/gearbox/transmissions", "transmission",
                currentGear=indication("/gearbox", "currentGear", "gear")),
        element("/gearbox/transmissions", "gearbox",
                oilTemperatur=indication("/gearbox", "oilTemperature", "gearbox", unitTemperature="C"))])
    angles = {}
    for axis in ("Roll", "Pitch"):
        for prefix, suffix in (("current", ""), ("positiveMaximum", "Max"), ("negativeMaximum", "Min")):
            name = prefix + axis + "Angle"
            angles[name] = indication("/vehicletiltangle", name, axis.lower() + suffix)
    result["/vehicletiltangle/angles"].append(element("/vehicletiltangle/angles", "angle", **angles))
    return result


PATHS = set(resources(None))
SERVICES = {"/" + path.split("/")[1] for path in PATHS}


def retrieve(service, path, body, data):
    if path == "/":
        return 200, [key[len(service):] for key in data if key.startswith(service + "/")]
    collection, _, key = path.lstrip("/").partition("/")
    items = data.get(f"{service}/{collection}")
    if items is None:
        return 404, {}
    if key:
        return next(((200, item) for item in items if item["id"] == key), (404, {}))
    search = body.get("search") or {}
    start, limit = body.get("offset", 0), body.get("limit", 100)
    if not isinstance(search, dict) or type(start) is not int or type(limit) is not int or start < 0 or limit < 1:
        return 400, {}
    rows = [item for item in items if all(item.get(k) == v for k, v in search.items())]
    page = rows[start:start + limit]
    return 200, dict(data=page, total=len(rows), offset=start, totalPages=max(1, math.ceil(len(rows) / limit)))


def guest_entry(entry, port):
    item = entry.get("element", {})
    for target in (item, item.get("metainfo", {})):
        if "locators" in target:
            target["locators"] = [s.replace(":14713/", f":{port}/") for s in target["locators"]]
    return entry


def simulated_entry(path, port):
    locators = [f"rudi-ws://localhost:{port}" + path]
    info = dict(type="viwi", external=True, locators=locators)
    item = dict(path=path, type="viwi", locators=locators, metainfo=info,
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, "p3853-pc:" + path)),
                serializationFormats=["application/json"])
    return dict(updateType="ADDED", element=item)


drive = Drive()
reads = Counter()
sent = Counter()
clients = set()


def guest(socket_path, origin):
    from websockets.asyncio.client import unix_connect

    return unix_connect(str(socket_path), uri="ws://localhost:14713/", origin=origin,
                        compression=None, open_timeout=4, max_size=8 * 1024 * 1024)


async def bridge(client, upstream, observe, port):
    from mmi_mcp import BrowserInput

    inputs = BrowserInput()
    subscriptions = {}
    registries = {}
    clock = BenchClock(client)

    async def publish(req, data):
        service, path, number = req["service"], req["path"], req["requestId"]
        body = req.get("body") or {}
        if req.get("command") != "retrieve":
            code, result = 405, {}
        elif not isinstance(body, dict):
            code, result = 400, {}
        else:
            code, result = retrieve(service, path, body, data)
        headers = {"$service-path": service, "$request-path": path,
                   "$request-command": "retrieve", "$client-id": "hmi"}
        await client.send(json.dumps(dict(type="actionResponse", requestId=number,
                                          statusCode=code, headers=headers, service=service, body=result)))
        if observe and code == 200 and path != "/":
            sent[service + "/" + path.split("/")[1]] += 1
        return result

    async def requests():
        async for raw in client:
            msg = json.loads(raw)
            if not isinstance(msg, dict):
                return
            number, service = msg.get("requestId"), msg.get("service")
            kind = msg.get("type")
            if not isinstance(service, (str, type(None))) or not isinstance(number, (str, int, type(None))):
                return
            if kind == "actionRequest" and not observe and msg.get("command") != "retrieve":
                await client.close(1008)
                return
            if service == inputs.service:
                inputs.track(msg)
            if service == "/time" and await clock.request(msg):
                continue
            if kind == "abortRequest":
                # Each RUDI service allocates its own request numbers.
                if service == "/registry":
                    registries.pop(number, None)
                if subscriptions.pop((service, number), None) is not None:
                    continue
            if kind == "actionRequest" and service in SERVICES:
                path = msg.get("path")
                if not isinstance(path, str) or not path.startswith("/"):
                    return
                body = msg.get("body") or {}
                if observe and path != "/" and service + "/" + path.split("/")[1] in PATHS:
                    reads[service + "/" + path.split("/")[1]] += 1
                result = await publish(msg, resources(drive.sample()))
                # P3853 requests a collection with autosubscribe and follows references
                # with long-lived retrieve calls on individual objects until abortRequest.
                single = len(path.strip("/").split("/")) == 2
                if (isinstance(body, dict) and body.get("autosubscribe", single) is True
                        and msg.get("command") == "retrieve"):
                    if len(subscriptions) >= 128:
                        await client.close(1008)
                        return
                    subscriptions[service, number] = (msg, body, result)
                continue
            if kind == "actionRequest" and service == "/registry":
                path = msg.get("path")
                if not isinstance(path, str) or not isinstance(msg.get("body") or {}, dict):
                    return
                if path in SERVICES and msg.get("command") == "retrieve":
                    await client.send(json.dumps(dict(
                        type="actionResponse", requestId=number, service=service, statusCode=200,
                        headers={"$request-command": "retrieve", "$request-path": path},
                        body=simulated_entry(path, port))))
                    continue
                if path == "/":
                    registries[number] = (msg.get("body") or {}).get("pattern", "/.*")
            await upstream.send(raw)

    async def replies():
        async for raw in upstream:
            msg = json.loads(raw)
            if msg.get("service") == "/time":
                clock.reply(msg)
                raw = json.dumps(msg)
            elif msg.get("service") == "/registry" and isinstance(msg.get("body"), dict):
                guest_entry(msg["body"], port)
                raw = json.dumps(msg)
            elif msg.get("service") == "/registry" and isinstance(msg.get("body"), list):
                key = msg.get("requestId")
                pattern = registries.get(key)
                include = set()
                if key in registries:
                    include = SERVICES if pattern in ("/.*", ".*", "^/.*", None) else {
                        path for path in SERVICES if pattern in (path, "^" + path + "$")}
                    registries.pop(key, None)
                msg["body"] = [guest_entry(e, port) for e in msg["body"]
                               if e.get("element", {}).get("path") not in SERVICES]
                msg["body"].extend(simulated_entry(path, port) for path in sorted(include))
                raw = json.dumps(msg)
            await client.send(raw)

    async def updates():
        while True:
            await asyncio.sleep(TICK)
            if not subscriptions:
                continue
            data = resources(drive.sample())
            for key, (msg, body, last) in list(subscriptions.items()):
                if key not in subscriptions:
                    continue
                _, value = retrieve(msg["service"], msg["path"], body, data)
                if not value:
                    continue  # An empty collection invalidates its references, not a zero reading.
                if last != value:
                    await publish(msg, data)
                    if key in subscriptions:
                        subscriptions[key] = (msg, body, value)

    tasks = [asyncio.create_task(fn()) for fn in (requests, replies, updates, clock.updates)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await inputs.release(upstream)


async def controls(client):
    while True:
        position = drive.position()
        await client.send(json.dumps(dict(mode=drive.mode, paused=drive.started is None,
                                          duration=drive.trip.duration if drive.mode == "route" else CYCLE[-1][0],
                                          position=round(position, 2), values=drive.sample(position),
                                          clients=len(clients), reads=reads, sent=sent)))
        try:
            drive.control(await asyncio.wait_for(client.recv(), TICK))
        except TimeoutError:
            pass


async def route_stream(client, token):
    from mmi_routes import get_trip

    trip = get_trip(token)
    if trip is None or drive.trip is not None:
        await client.close(1008, "busy" if drive.trip is not None else "expired")
        return
    # One map owns the clock for this telemetry bench. Other clients only see
    # the instruments, never the owner's route, token or geographic position.
    drive.trip = trip
    drive.mode, drive.elapsed, drive.started = "route", 0, time.monotonic()
    try:
        while drive.mode == "route":
            sample = trip.sample(drive.position())
            await client.send(json.dumps(sample))
            if sample["done"]:
                return
            try:
                await asyncio.wait_for(client.recv(), TICK)
            except TimeoutError:
                continue
            await client.close(1008)
            return
    finally:
        if drive.mode == "route":
            drive.control("idle")
        drive.trip = None


async def handle(client, socket_path=SOCKET, port=14714, origin=ORIGIN):
    from websockets.exceptions import WebSocketException

    if client.request.headers.get("Host") not in {f"localhost:{port}", f"127.0.0.1:{port}"}:
        await client.close(1008)
        return
    path = client.request.path
    try:
        if path == "/control":
            await controls(client)
        elif re.fullmatch(r"/route/[a-f0-9]{32}", path):
            await route_stream(client, path.rsplit("/", 1)[1])
        elif path in ("/", "/probe"):
            async with guest(socket_path, origin) as upstream:
                if path == "/":
                    clients.add(client)
                await bridge(client, upstream, path == "/", port)
        else:
            await client.close(1008)
    except (OSError, TimeoutError, WebSocketException, json.JSONDecodeError):
        pass
    finally:
        clients.discard(client)


class Lab(View):
    ws_port = 14714
    # Keep USB, standalone drive playback and the native peer on their own ports.
    map_port = 29734
    scene_only = True

    def do_GET(self):
        if self.headers.get("Host") == "127.0.0.1:29734":
            self.send_response(302)
            self.send_header("Location", ORIGIN + "/")
            self.end_headers()
            return
        super().do_GET()

    def document(self, path):
        if path == "/":
            return Path(__file__).with_suffix(".html").read_bytes(), "text/html; charset=utf-8"
        if path == "/display":
            return super().document("/")
        if path in ("/j285.js", "/mmi_esel.js") or path in MAP_FILES:
            return super().document(path)
        if path == "/etc/eso/rudi.json":
            return json.dumps(CONFIG).encode(), "application/json"
        return None

    def log_message(self, fmt, *args):
        pass  # The display may request hundreds of local assets.


async def server():
    from websockets.asyncio.server import serve

    with RAMDISK.open("rb") as disk, ThreadingHTTPServer(("127.0.0.1", 29734), Lab) as http:
        http.disk, http.files = disk, index_files(disk)
        async with serve(handle, "127.0.0.1", 14714, origins=[ORIGIN], compression=None):
            threading.Thread(target=http.serve_forever, daemon=True).start()
            print(ORIGIN, flush=True)
            await asyncio.Future()


async def status(wait):
    from websockets.asyncio.client import connect
    from websockets.exceptions import WebSocketException

    deadline = time.monotonic() + (110 if wait else 0)
    services = ["/ui", "/sound", "/perceivablecontext", "/system", "/addressbook", "/personalisation"]
    while True:
        try:
            async with asyncio.timeout(6), connect(ADDRESS + "/probe", origin=ORIGIN, proxy=None) as ws:
                for number, name in enumerate(services, 1):
                    await ws.send(json.dumps(dict(type="actionRequest", service=name, path="/", body={},
                                                  requestId=number, command="retrieve", headers=None)))
                ready = set()
                while len(ready) < len(services):
                    reply = json.loads(await ws.recv())
                    if reply.get("type") == "actionResponse" and reply.get("statusCode") == 200 and reply.get("body"):
                        ready.add(reply["service"])
                    elif reply.get("type") in ("actionError", "actionResponse"):
                        raise RuntimeError("RUDI still starting")
            async with connect(ADDRESS + "/control", origin=ORIGIN, proxy=None, open_timeout=3) as ws:
                sample = json.loads(await asyncio.wait_for(ws.recv(), 3))
            print(f"{ORIGIN}/ | RUDI {len(ready)}/6 | {sample['mode']} | clients={sample['clients']}")
            print("Synthetic source:", sample["values"])
            print("Display requests:", sample["reads"])
            print("Display replies:", sample["sent"])
            return
        except (OSError, TimeoutError, WebSocketException, RuntimeError) as error:
            if time.monotonic() >= deadline:
                raise SystemExit(f"Telemetry unavailable: {error}") from error
            await asyncio.sleep(1)


if __name__ == "__main__":
    os.umask(0o077)
    asyncio.run(status("--wait" in sys.argv) if "--status" in sys.argv else server())
