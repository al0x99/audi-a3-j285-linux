"""Private simulator process, one VSS writer and a local-only command socket."""
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
import json
import math
import os
import signal
import socket
import subprocess as sp
import sys
import time

from lab import road_world
from lab.road_dynamics import Car, STEP_MS
from . import scenarios, vss
from .cluster import private_container, require
from .comfort import RoadComfort
from .livi_client import LivIClient
from .road_live import RoadLive, vehicle_patch
from .sound import TRACKS
from .wheel import KEYS, STEPS, Wheel
from .windows import LIVE, EVIDENCE, atomic, encode

CORE = "/opt/native/out/bin/livi-core"
CONTROL = LIVE / "control.sock"
CONFIG = {
    "language": "en", "timezone": "Europe/Rome", "speedUnit": "kmh",
    "mainScreenWidth": 1280, "mainScreenHeight": 720,
    "clusterScreenActive": True, "clusterScreenWidth": 1920, "clusterScreenHeight": 720,
    "clusterLayout": "livi.navMini",
    "auxScreenActive": False, "auxScreenWidth": 800, "auxScreenHeight": 480,
    "kiosk": {"main": False, "cluster": False, "aux": False},
    "media": {"main": True, "cluster": False, "aux": False},
    "dashboard": {"main": False, "cluster": True, "aux": False},
    "camera": {"main": False, "cluster": False, "aux": False},
}
NS = 1_000_000_000
BRIDGE = os.environ.get("A3_ARCHIVE_SIMULATED") == "1"
VIDEO = os.environ.get("A3_WAYLAND_VIDEO") == "1"
MUSIC_CARD = os.environ.get("A3_MUSIC_CARD") == "1"
VIEW = None
if "A3_VIEW_PARK" in os.environ:
    from . import view_park
    require(BRIDGE and not MUSIC_CARD and not os.getenv("A3_ROAD_RUN"), "Invalid VIEW mode")
    VIEW = view_park.binding(**view_park.decode(os.environ["A3_VIEW_PARK"]))
if VIDEO:
    from . import wayland


def event(event_type, **values):
    row = dict(event=event_type, ns=time.monotonic_ns(), **values)
    with (EVIDENCE / "events.jsonl").open("ab") as log:
        log.write(encode(row))
    return row


def window(name):
    value = sp.check_output(["xdotool", "search", "--sync", "--onlyvisible", "--name", f"^{name}$"],
                            stderr=sp.DEVNULL, timeout=16, text=True).strip()
    require(value.isdecimal(), "Missing or ambiguous display")
    return value


def pid(wid):
    return int(sp.check_output(["xdotool", "getwindowpid", wid], timeout=2))


def touch(wid, ui, args):
    x, y = args["x"], args["y"]
    require(type(x) is int and type(y) is int and 0 <= x < 1280 and 0 <= y < 720, "Outside Main")
    if VIDEO:
        return wayland.touch(wid, x, y)
    require(wid == window("LIVI") and pid(wid) == ui, "Unexpected input target")
    sp.run(["xdotool", "mousemove", "--window", wid, str(x), str(y), "click", "1"],
           check=True, timeout=2)
    return dict(x=x, y=y, target="main", delivered_to="Xvfb", applied=None)


def playback(wid, ui, client, action, focus=None, *, explicit=False):
    require(action in ("play", "pause", "toggle", "state", "observe"), "Invalid media control")
    root = "Vehicle.Cabin.Infotainment."
    current = root + "HMI.CurrentPage"
    fields = [root+"Media.Played."+k for k in ("Source", "Track", "Position", "Duration", "PlaybackRate")]
    uri = root + "Media.Played.URI"
    repeat = root + "Media.Played.RepeatMode"
    volume = root + "Media.Volume"

    def wait_page(page):
        for _ in range(25):
            if client.get([current])[current] == page:
                time.sleep(.6)
                return
            time.sleep(.1)
        raise RuntimeError("Missing media page")

    def set_value(field, value):
        sp.run([CORE, "api", "set", f"Cabin.Infotainment.HMI.{field}={value}"],
               stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=3, check=True)

    def read():
        extra = [uri] if VIDEO else [repeat] if MUSIC_CARD else []
        data = client.get([*fields, volume, *extra])
        source, track, position, duration, rate = (data[key] for key in fields)
        level = int(data[volume]) if data[volume].isdigit() else None
        video = VIDEO and track == wayland.movie.NAME and data[uri] == str(wayland.movie.VIDEO)
        meta = dict(wayland_video=True, kind=None, video_id=None) if VIDEO else {}
        if MUSIC_CARD:
            meta["repeat"] = data[repeat]
        if source != "DISK" or (track not in TRACKS and not video):
            return dict(track=None, playing=False, position_ms=0, duration_ms=None, volume=level, **meta)
        if VIDEO:
            meta.update(kind="video" if video else "audio", source=source)
            if video:
                meta.update(uri=data[uri], video_id=wayland.visible(LIVE))
        # A previous/seek operation briefly reports zero duration even when a track is selected.
        expected = str(wayland.movie.SECONDS*1000) if video else "60000"
        require(position.isdigit() and duration in (expected, "0") and rate in ("0", "0.0", "1", "1.0"),
                "Unexpected playback metadata")
        return dict(track=track, playing=rate in ("1", "1.0"), position_ms=int(position),
                    duration_ms=int(duration) or None, volume=level, **meta)

    started = time.monotonic_ns() if focus else None
    before = read()
    if action == "observe":
        atomic(LIVE / "media.json", encode(dict(ns=time.monotonic_ns(), **before)))
        if focus:
            def send(key):
                set_value("Key", key)
                return True
            focus.observe(started, before, read, send)
        return
    play = action == "play" or (action == "toggle" and not before["playing"])
    if action == "state" or play == before["playing"]:
        # An automatic key can still be queued even after the phone or its focus was lost.
        if (explicit and action in ("play", "pause") and MUSIC_CARD and "A3_CALL_FOCUS" in os.environ
                and before["track"] in TRACKS):
            set_value("Key", action)
            return event("media", **before, action=action, sink="virtual", changed=None,
                         submitted=True, confirmed=False)
        return event("media", **before, action=action, sink="virtual", changed=False)
    if before["track"]:
        set_value("Key", "play" if play else "pause")
    else:
        set_value("CurrentPage", "/media/sources")
        wait_page("/media/sources")
        touch(wid, ui, dict(x=200, y=197))
        wait_page("/media/local")
        if VIDEO:
            # Local has two roots. Videos is second, then ".." precedes the movie.
            touch(wid, ui, dict(x=250, y=145))
            time.sleep(.65)
            touch(wid, ui, dict(x=250, y=145))
        else:
            touch(wid, ui, dict(x=250, y=93))
    for _ in range(30):
        after = read()
        if VIDEO and play and (not before["track"] or before["kind"] == "video"):
            if after["kind"] != "video" or after["video_id"] in (None, before["video_id"]):
                time.sleep(.1)
                continue
        if (after["track"] and after["duration_ms"] and after["playing"] == play and
                (not play or after["position_ms"] != before["position_ms"])):
            if MUSIC_CARD and play and not before["track"] and after["repeat"] == "OFF":
                # The two-minute playlist is shorter than the simulated drive.
                touch(wid, ui, dict(x=860, y=638))
                for _ in range(15):
                    time.sleep(.1)
                    after = read()
                    if after["repeat"] == "ALL":
                        break
                event("repeat", confirmed=after["repeat"] == "ALL")
            return event("media", **after, action=action, sink="virtual", changed=True)
        time.sleep(.1)
    raise RuntimeError("Local playback unconfirmed")


class Vehicle:
    def __init__(self, client):
        self.client = client
        self.seq = self.last_scenario = self.scenario_id = 0
        self.values = {}
        self.comfort = {}
        self.night = None
        self.road = None
        self.view_ready = self.view_failed = False
        self.view_ops = ("check", "media", "check")
        self.park_since = self.last_park = 0
        self.select("park", 0)
        if os.environ.get("A3_ROAD_RUN"):
            self.name = "road"
            self.road = RoadLive(Path("/road"), os.environ["A3_ROAD_RUN"], os.environ["A3_ROAD_DRIVE"])
            self.link_state = None
            event("road", run=self.road.run, drive=self.road.drive, read_only=True, max_age_ms=500)

    def select(self, name, seconds):
        require(name in ("park", "city", "highway", "manual"), "Unknown scenario")
        require(not BRIDGE or name == "park", "The A1 source is a stationary test")
        require(not VIDEO or name == "park", "Wayland video is parked only")
        require(not self.road, "The paired road owns the simulation")
        require(type(seconds) in (float, int) and math.isfinite(seconds) and 0 <= seconds <= 7200,
                "Invalid duration")
        require(name not in ("city", "highway") or seconds >= 1, "Short scenario")
        self.scenario_id += 1
        self.name = name
        self.plant = RoadComfort()
        route = road_world.route()
        motorway = route["kind"].index(road_world.MOTORWAY) * route["step_m"]
        self.world = road_world.World(start_m=motorway + 100 if name == "highway" else 20)
        if name != "manual":
            self.world.weather["traffic"] = False
            self.world.others.clear()
        self.steer = 0.0
        self.pedals_until = 0
        self.lights = "low"
        self.blink = None
        self.start = self.due = time.monotonic_ns()
        self.generator = None
        self.index = -1
        self.finished = False
        self.seconds = seconds
        self.published_end = False
        if name in ("city", "highway"):
            self.generator = scenarios.states(name, seconds, 15, world=self.world)
        else:
            self.car = Car(fuel_l=38, ambient_c=20, coolant_c=88, oil_c=92)
            self.car.command(dict(ignition="on" if VIEW else "start", brake=.4))
        return event("scenario", name=name, seconds=seconds, scenario_id=self.scenario_id)

    def drive(self, data, *, scenario_id=None):
        special = {"steer", "lights", "blink"}
        require(self.name == "manual" and isinstance(data, dict) and data and
                data.keys() <= {"throttle", "brake", "selector", "ignition", "target_kmh"} | special,
                "Use manual mode first")
        steer = data.get("steer", self.steer)
        lights = data.get("lights", self.lights)
        blink = data.get("blink", self.blink)
        require(type(steer) in (float, int) and -1 <= steer <= 1, "Invalid steering")
        require(lights in ("off", "low", "parking") and blink in (None, "left", "right"), "Invalid lamps")
        controls = {k: v for k, v in data.items() if k not in special}
        if scenario_id is not None:
            require(type(scenario_id) is int and scenario_id == self.scenario_id,
                    "Driving session changed")
        if controls:
            self.car.command(controls)
        self.steer, self.lights, self.blink = steer, lights, blink
        self.due = time.monotonic_ns()
        if {"throttle", "brake", "steer", "target_kmh"} & data.keys():
            moving_input = self.car.throttle or steer or self.car.target_kmh
            self.pedals_until = self.due + 650_000_000 if scenario_id is not None and moving_input else 0
        return event("pedals", data=data)

    def cabin(self, data):
        require(isinstance(data, dict) and data and data.keys() <= {
            "target_c", "fan_step", "thermal_enabled", "door.FL", "door.FR", "door.RL", "door.RR",
            "belt.FL", "occupied.FL", "wheel_heat", "night"}, "Unknown control")
        require(not self.road or "night" not in data, "The paired road owns world lighting")
        for key, value in data.items():
            require(type(value) is bool if key == "night" else self.plant._controls[key][1](value),
                    f"Invalid {key}")
        self.comfort.update({k: v for k, v in data.items() if k != "night"})
        self.night = data.get("night", self.night)
        self.due = time.monotonic_ns()
        return event("cabin", data=data)

    def poll_road(self, now):
        sample = self.road.poll()
        if sample is None:
            self.due = now + (500_000_000 if self.road.closed else 16_666_667)
            status = self.road.status
            if status != "unchanged" and status != self.link_state:
                self.link_state = status
                if self.values:
                    self.client.publish(vehicle_patch(self.values, {}))
                    self.values = {}
                info = event("road_lost", status=status, closed=self.road.closed, tick=self.road.last_tick,
                             rejected=self.road.rejected)
                atomic(LIVE / "vehicle.json", encode(dict(info, scenario="road", vehicle=None,
                                                        road_run=self.road.run, drive=self.road.drive)))
            return None
        if self.link_state != "fresh":
            event("road_ready", tick=sample.tick, age_us=sample.age_us, rejected=self.road.rejected)
        self.link_state = "fresh"
        if sample.state["reset"]:
            self.plant = RoadComfort()
        self.row = sample.state
        return sample

    def tick(self):
        now = time.monotonic_ns()
        if now < self.due:
            return
        if self.pedals_until and now >= self.pedals_until:
            self.car.command({"throttle": 0, "brake": .4})
            self.steer = self.pedals_until = 0
            event("pedal_timeout", scenario_id=self.scenario_id)
        elapsed = now - self.start
        index = elapsed * 15 // NS
        sample = None
        if self.road:
            sample = self.poll_road(now)
            if sample is None:
                return
        elif self.generator is not None and not self.finished:
            while self.index < index:
                row = next(self.generator, None)
                if row is None:
                    self.finished = True
                    event("scenario_end", scenario_id=self.scenario_id, name=self.name)
                    break
                self.row = row
                self.index += 1
        if self.generator is None and not self.road:
            if BRIDGE and not VIEW:
                # Exercise the native LIVI tachometer with the simulated gearbox in park.
                t = elapsed / NS
                self.car.command(dict(throttle=.42 + .33 * math.sin(t) if not 52 <= t < 57 else 0))
            ticks = elapsed * 1000 // (NS * STEP_MS) - self.car.t_ms // STEP_MS
            for _ in range(ticks):
                self.car.advance()
                self.world.advance(STEP_MS / 1000, self.car.mps * STEP_MS / 1000, self.steer)
            self.world.events.clear()
            self.row = scenarios.state(self.car, self.lights, self.blink, self.name, index, elapsed/NS, 0)
            self.row["world"] = self.world.snapshot()
            self.row["inputs"]["steer"] = self.steer
            if BRIDGE:
                require(self.car.selector == "P" and self.car.mps == 0, "Unexpected motion")
        if self.night is not None:
            self.row["world"]["weather"]["night"] = self.night
        if VIEW:
            # Keep the native indicators moving while the engine is off and the car stays parked.
            self.row["lamps"].update(left=True, right=True)
        motion = sample.values if sample else vss.signals(self.row)
        if VIDEO or VIEW:
            require(self.name == "park" and self.car.selector == "P" and self.car.mps == 0,
                    "Unexpected motion in parked simulator")
            motion["Vehicle.Chassis.ParkingBrake.IsEngaged"] = True
        extra = self.plant.signals(self.row, self.comfort)
        require(not motion.keys() & extra.keys(), "Duplicate VSS owner")
        values = motion | extra
        if VIEW:
            require(not self.view_failed and self.scenario_id == 1
                    and vss.encode_viss({k: values[k] for k in view_park.PARK}) == view_park.PARK,
                    "VIEW requires Park, both brakes, zero speed, RPM and throttle")
        if sample or values != self.values or self.last_scenario != self.scenario_id or self.published_end != self.finished:
            removed = sorted(self.values.keys() - values.keys())
            sent = self.client.publish(vehicle_patch(self.values, values))
            self.published_end = self.finished
            self.values = values
            self.seq += 1
            self.last_scenario = self.scenario_id
            row = self.row["car"]
            data = dict(scenario=self.name, scenario_id=self.scenario_id, seq=self.seq,
                        seconds=self.seconds, finished=self.finished, elapsed_ms=elapsed // 1_000_000,
                        source="SIMULATED", tick=self.row["tick"], sample_ns=now, **sent,
                        vehicle={k: row[k] for k in ("speed_kmh", "tach_rpm", "selector", "gear",
                                                     "ignition", "fuel_l", "range_km", "coolant_c", "oil_c",
                                                     "direction", "throttle", "brake", "target_kmh")},
                        controls=self.comfort, night=self.row["world"]["weather"]["night"])
            if removed:
                data["cleared"] = removed
            if sample:
                data.update(road_run=sample.run, drive=sample.drive, road_us=sample.host_us,
                            age_us=sample.age_us, rejected=self.road.rejected, input_id=self.row["input_id"])
            with (EVIDENCE / "feed.jsonl").open("ab") as log:
                log.write(encode(dict(data, values=values)))
            self.current = data
        if VIEW and self.view_ready:
            start = time.monotonic_ns()
            actual = self.client.get(list(view_park.PARK))
            if not self.last_park or time.monotonic_ns() - self.last_park > view_park.PARK_NS:
                self.park_since = start
            row = event("view_park", binding=VIEW, start_ns=start, since_ns=self.park_since, seq=self.seq, values=actual)
            self.last_park = view_park.park(row, VIEW, time.monotonic_ns())
            atomic(LIVE / "view-park.json", encode(row))
        atomic(LIVE / "vehicle.json", encode(dict(self.current, world=self.row["world"], lamps=self.row["lamps"])))
        self.due = self.start + ((index + 1) * NS + 14) // 15
        if self.finished or (self.name == "park" and not BRIDGE):
            self.due = now + 500_000_000

    def revoke_view(self):
        self.view_failed = True
        (LIVE / "view-park.json").unlink(missing_ok=True)

    def check(self):
        require(self.values, "No fresh state to verify")
        expected = vss.encode_viss(self.values)
        # A feed acknowledgement can precede the core's public VISS mirror.
        # Hold the state fixed and repeat only the read, recording every partial observation.
        started = time.monotonic_ns()
        partial = []
        for _ in range(25):
            received = self.client.get(expected)
            different = [k for k, v in expected.items() if received.get(k) != v]
            elapsed = time.monotonic_ns() - started
            if not different or elapsed >= NS:
                break
            partial.append(dict(after_ns=elapsed, different=different))
            time.sleep(.01)
        return event("readback", seq=self.seq, total=len(expected), different=different,
                     read_ns=elapsed, partial=partial)

def handle(request, vehicle, wheel, wid, ui, viewer, pool):
    if VIEW:
        if (vehicle.view_failed or not vehicle.view_ops or request.keys() != {"op", "sent_ns"}
                or request["op"] != vehicle.view_ops[0] or type(request["sent_ns"]) is not int
                or not 0 <= time.monotonic_ns() - request["sent_ns"] <= NS):
            vehicle.revoke_view()
            raise ValueError("Unexpected input in parked VIEW session")
        vehicle.view_ops = vehicle.view_ops[1:]
    op = request["op"]
    event("request", op=op, submitted_ns=request.get("sent_ns"))
    if op == "scenario":
        name = request["name"]
        return vehicle.select(name, request.get("seconds", {"city": 30, "highway": 40}.get(name, 0)))
    if op == "drive":
        return vehicle.drive(request["controls"], scenario_id=request.get("scenario_id"))
    if op == "cabin":
        return vehicle.cabin(request["controls"])
    if op == "road_check":
        require(vehicle.road is not None and not VIEW, "Expected a paired road session")
        # A check can arrive after the road state was withdrawn. Leave the failure
        # visible without ending acquisition before a fresh sample can arrive.
        if not vehicle.values:
            closed = vehicle.road.closed and vehicle.road.status == "end"
            return event("road_closed" if closed else "readback_unavailable",
                         tick=vehicle.road.last_tick, status=vehicle.road.status, seq=vehicle.seq)
        return vehicle.check()
    if op == "check":
        result = vehicle.check()
        if VIEW:
            require(not result["different"], "VIEW VSS mismatch")
        return result
    pending = pool.submit(ui_command, request, wheel, wid, ui, viewer)
    while not pending.done():
        vehicle.tick()
        wait([pending], timeout=max(.001, min(.25, (vehicle.due - time.monotonic_ns()) / NS)))
    return pending.result()


def ui_command(request, wheel, wid, ui, viewer):
    op = request["op"]
    if VIDEO and op in ("media", "touch", "wheel"):
        wayland.parked(viewer)
    if op == "media":
        return playback(wid, ui, viewer, request.get("action", "play"), explicit="action" in request)
    if op == "wheel":
        key = request["key"]
        require(key in (*KEYS, *STEPS, "volume") and key != "voice", "Key unavailable in local simulation")
        return event("wheel", result=wheel.send(key, request.get("level")))
    if op == "touch":
        return event("touch", result=touch(wid, ui, request))
    if op == "snapshot":
        name = f"displays-{time.monotonic_ns()}.png"
        if VIDEO:
            wayland.snapshot(wid, EVIDENCE / name)
            return event("snapshot", file=name)
        require(wid == window("LIVI") and pid(wid) == ui, "Unexpected input target")
        sp.run(["ffmpeg", "-loglevel", "error", "-nostdin", "-f", "x11grab", "-framerate", "30",
                "-draw_mouse", "0", "-video_size", f"{1280 + CONFIG['clusterScreenWidth']}x720",
                "-i", ":77.0", "-frames:v", "1", "-threads", "2", str(EVIDENCE / name)],
               timeout=6, check=True)
        return event("snapshot", file=name)
    raise ValueError("Unknown request")


def serve(processes, wid, ui, alive):
    # This file is the public trust anchor of this session's local API in tmpfs.
    ca = Path(os.environ["XDG_CONFIG_HOME"]) / "LIVI/api/tls/cert.pem"
    with (socket.socket(socket.AF_UNIX) as server, LivIClient(CORE, cafile=ca, timeout=3) as client,
          LivIClient(CORE, cafile=ca, timeout=3) as viewer, ThreadPoolExecutor(max_workers=1) as pool):
        vehicle, wheel = Vehicle(client), Wheel(core=CORE)
        server.bind(str(CONTROL))
        server.listen(4)
        focus = None
        if "A3_CALL_FOCUS" in os.environ:
            import select
            from . import call_focus
            require(MUSIC_CARD and not (VIEW or BRIDGE or VIDEO), "Invalid call focus mode")
            owner = call_focus.binding(os.environ["A3_ROAD_RUN"], os.environ["A3_ROAD_DRIVE"],
                                       os.environ["A3_CALL_FOCUS"])
            focus = call_focus.Focus(owner, TRACKS, lambda: bool(select.select([server], [], [], 0)[0]), event)
        vehicle.tick()
        result = vehicle.check()
        require(not result["different"], "Initial VSS readback mismatch")
        vehicle.view_ready = True
        until = time.monotonic() + (119 if BRIDGE else 3 * 3600)
        media_due = 0
        while alive() and time.monotonic() < until:
            for proc in processes:
                require(proc.poll() is None, f"Unexpected process exit {proc.returncode}")
            vehicle.tick()
            if time.monotonic() >= media_due or (focus and focus.needs_readback()):
                try:
                    if focus:
                        pending = pool.submit(playback, wid, ui, viewer, "observe", focus)
                        while not pending.done():
                            vehicle.tick()
                            wait([pending], timeout=max(.001, min(.25, (vehicle.due - time.monotonic_ns()) / NS)))
                        pending.result()
                    else:
                        playback(wid, ui, viewer, "observe")
                except (ValueError, KeyError, RuntimeError) as exc:
                    if focus:
                        focus.cancel("media_unavailable")
                    event("media_unavailable", reason=type(exc).__name__)
                media_due = time.monotonic() + .5
            server.settimeout(max(.001, min(.25, (vehicle.due - time.monotonic_ns()) / NS)))
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            with connection:
                connection.settimeout(1)
                try:
                    with connection.makefile("rb") as stream:
                        message = stream.readline(4097)
                    require(len(message) <= 4096 and message.endswith(b"\n"), "Invalid packet")
                    request = view_park.decode(message) if VIEW else json.loads(message)
                    require(type(request) is dict, "Invalid command")
                    if focus and call_focus.manual(request):
                        focus.cancel("manual")
                    response = handle(request, vehicle, wheel, wid, ui, viewer, pool)
                    reply = encode(dict(ok=True, **response))
                except (OSError, KeyError, TypeError, RuntimeError, ValueError, sp.SubprocessError) as exc:
                    if VIEW:
                        vehicle.revoke_view()
                    reply = encode(dict(ok=False, error=type(exc).__name__))
                    event("command_failed", reason=type(exc).__name__)
                try:
                    connection.sendall(reply)
                except OSError:
                    if VIEW:
                        vehicle.revoke_view()
                    event("response_lost")


def main():
    private_container()
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    processes = []
    statuses = {}

    def spawn(name, *args, stdout=sp.DEVNULL, env=None):
        process = sp.Popen(args, stdin=sp.DEVNULL, stdout=stdout, env=env,
                           stderr=None if name in ("capture", "audio", "bridge") else sp.DEVNULL)
        processes.append((name, process))
        return process

    config = Path(os.environ["HOME"]) / ".config/LIVI"
    config.mkdir(parents=True, mode=0o700, exist_ok=True)
    width = int(os.environ.get("A3_WIDTH", 1920))
    require(width in (1280, 1920), "Invalid width")
    CONFIG["clusterScreenWidth"] = width
    if VIEW and not VIDEO:
        # Use the native track progress bar while the original Audi gauges stay at zero.
        CONFIG["media"]["cluster"] = True
        CONFIG["dashboard"]["cluster"] = False
    if VIDEO:
        require(width == 1920 and not os.environ.get("A3_ROAD_RUN")
                and (not BRIDGE or os.environ.get("A3_RECORD") == "1"),
                "Wayland video requires a parked session")
        CONFIG.update(projectionWidth=1280, projectionHeight=720)
    atomic(config / "config.json", encode(CONFIG))
    atomic(EVIDENCE / "config.json", encode(CONFIG))
    try:
        screen = ("3456x984x24", "-dpi", "96") if VIDEO else (f"{1280+width}x720x24",)
        display = spawn("xvfb", "Xvfb", ":77", "-screen", "0", *screen,
                        "-nolisten", "tcp", "-noreset")
        for _ in range(120):
            if sp.run(["xdpyinfo"], stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=1).returncode == 0:
                break
            time.sleep(.025)
        else:
            raise RuntimeError("Xvfb startup timed out")
        if VIDEO:
            wid = wayland.launch(processes, spawn, CORE)
            ui = wid["ui"]
            event("windows", **wid)
            capture_args = (json.dumps(wid),)
        else:
            spawn("core", CORE)
            wid, aux = window("LIVI"), window("Cluster")
            ui = pid(aux)
            require(wid != aux and ui == pid(wid), "Missing independent windows")
            sp.run(["xdotool", "windowmove", wid, "0", "0", "windowmove", aux, "1280", "0"],
                   check=True, timeout=2)
            event("windows", main=wid, cluster=aux, ui=ui)
            capture_args = (str(ui), wid, aux, str(width))
        capture = (sys.executable, "-B", "-m", "lab.livi.windows", *capture_args)
        if VIDEO and BRIDGE:
            with (EVIDENCE / "capture.log").open("xb", buffering=0) as stream:
                spawn("capture", *capture, stdout=stream)
        else:
            spawn("capture", *capture)
        audio = spawn("audio", sys.executable, "-B", "-m", "lab.livi.monitor")
        if BRIDGE and not VIDEO:
            with (EVIDENCE / "capture.log").open("xb", buffering=0) as stream:
                spawn("bridge", sys.executable, "-B", "-m", "lab.livi.cluster", "--width", str(width),
                      "--window-id", aux, "--pid", str(ui), "--out", "/frames", stdout=stream)
        serve([process for _, process in processes], wid, ui, lambda: running)
    finally:
        CONTROL.unlink(missing_ok=True)
        if VIEW:
            (LIVE / "view-park.json").unlink(missing_ok=True)
        for name, process in reversed(processes):
            if process.poll() is None:
                process.terminate()
            try:
                statuses[name] = process.wait(6)
            except sp.TimeoutExpired:
                process.kill()
                statuses[name] = process.wait()
        event("shutdown", exits=statuses)
        atomic(EVIDENCE / "exit.json", encode(statuses))


if __name__ == "__main__":
    main()
