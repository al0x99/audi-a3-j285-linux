# /// script
# requires-python = ">=3.12"
# dependencies = ["websockets==17.4", "unicorn==2.1.4"]
# ///
"""Independent loopback display for the SW0088 lab. Does not boot a guest."""
import argparse
import asyncio
from collections import deque
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import struct
import sys
import tempfile
import threading
import time
import zlib

from mmi_j285_board import LOCAL, TOOLS, MMIPlayer, bitmap, parse_player, private_directory
from mmi_radio_menu import RadioView, bridge, server

ROOT = LOCAL / "j285/research-0088"
WIDTH, HEIGHT = 1920, 720
FRAME_BYTES = WIDTH * HEIGHT * 4
MAX_AGE_US = 2_500_000
ANNOTATION_BYTES = WIDTH * 2 * 3
MFL_KEYS = ("view", "left", "right", "up", "down", "ok")


def read_private(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > limit:
            raise ValueError("Invalid viewer file")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("Viewer file changed during read")
        return data


def natural(value):
    return type(value) is int and 0 <= value < 2**53


def host_us():
    # This is the runner's clock. macOS time.monotonic() has a different epoch.
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1000


def replace_private(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def publish_annotations(directory, instance, layout, pixels):
    """Keep the original HMI and DisplayManager surfaces separate from A1."""
    from mmi_j285_fpk import validate_hmi, validate_layer

    if not isinstance(layout, list) or len(layout) != 2:
        raise ValueError("Expected two annotation surfaces")
    offset = 0
    surfaces = []
    for (name, row), rect in zip((("HMI", HEIGHT), ("DisplayManager", HEIGHT + 62)), layout):
        if not isinstance(rect, list) or len(rect) != 4 or not all(map(natural, rect)):
            raise ValueError("Invalid annotation geometry")
        x, y, width, height = rect
        if (x, y, width, height) != (0, row, WIDTH, 2):
            raise ValueError("Annotation surface outside the FPK layer")
        surfaces.append(dict(name=name, offset=offset, x=x, y=y, width=width, height=height))
        offset += width * height * 3
    if len(pixels) != offset:
        raise ValueError("Expected a complete DisplayManager surface")
    validate_hmi(pixels[:ANNOTATION_BYTES])
    validate_layer(pixels[ANNOTATION_BYTES:])
    header = dict(source="BrowserFpk", instance=instance, format="RGB24", surfaces=surfaces,
                  monotonic_us=time.monotonic_ns() // 1000, sha256=hashlib.sha256(pixels).hexdigest())
    private_directory(directory)
    replace_private(directory / "fpk.rgb", pixels)
    replace_private(directory / "fpk.json", json.dumps(header).encode())


def mmi_instance(directory):
    try:
        info = (directory / "r.sock").stat()
    except FileNotFoundError:
        return None
    if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid():
        return f"{info.st_ino}-{info.st_ctime_ns}"
    return None


async def paired_player(directory, instance, action, number):
    """Keep every player request, including retries, on the selected experiment."""
    from mmi_telemetry import guest
    from websockets.exceptions import WebSocketException

    def check_peer():
        if not instance or mmi_instance(directory) != instance:
            raise RuntimeError("The selected SW0088 session is offline or has changed")
        if not (directory / "media.sock").is_socket():
            raise RuntimeError("This SW0088 session was started without --media")

    @asynccontextmanager
    async def channel():
        check_peer()
        async with guest(directory / "r.sock", "http://localhost:3857") as ws:
            try:
                check_peer()
            except RuntimeError:
                await ws.close()
                raise
            yield ws
        check_peer()

    try:
        async with asyncio.timeout(35):
            await MMIPlayer(channel).control(action, number)
    except TimeoutError:
        raise RuntimeError(f"No paired MMI confirmation for {action} before the timeout") from None
    except WebSocketException:
        raise RuntimeError("The paired MMI closed its RUDI channel") from None


class KombiTrace:
    """Keep only the display fields needed to correlate BrowserFpk and the UART trace."""

    def __init__(self):
        self.lock = threading.Lock()
        self.rows = deque(maxlen=256)
        self.instance = None
        self.channel = 0

    def connect(self, instance):
        with self.lock:
            if self.instance != instance:
                self.instance = instance
                self.rows.clear()
            self.channel += 1
            channel = self.channel
        paths = {}

        def observe(outgoing, raw):
            if not isinstance(raw, str) or "/kombisync" not in raw or len(raw) > 65536:
                return
            try:
                msg = json.loads(raw)
            except (ValueError, RecursionError):
                return
            if not isinstance(msg, dict) or msg.get("service") != "/kombisync":
                return
            number = msg.get("requestId")
            if not natural(number):
                return
            path = msg.get("path") or paths.get(number)
            if not isinstance(path, str) or not re.fullmatch(
                    r"/(?:(?:mmi|kombi)display(?:requests|responses|statuses)|lastmoderequests)(?:/\d+)?", path):
                return
            if outgoing and len(paths) < 128:
                paths[number] = path
            row = dict(host_us=host_us(), connection=channel, requestId=number,
                       direction="HMI" if outgoing else "P3853", path=path)
            for name in ("type", "command"):
                value = msg.get(name)
                if isinstance(value, str) and re.fullmatch("[a-zA-Z]{1,32}", value):
                    row[name] = value
            if natural(msg.get("statusCode")):
                row["statusCode"] = msg["statusCode"]
            body = msg.get("body")
            body = body.get("data", body) if isinstance(body, dict) else body
            if isinstance(body, list):
                body = body[0] if body else None
            if isinstance(body, dict):
                for data, keys in ((body, ("sessionId", "context", "state", "style")),
                                   (body.get("coreData"), ("viewsize", "focus"))):
                    if isinstance(data, dict):
                        row.update({k: data[k] for k in keys if type(data.get(k)) is int and -1 <= data[k] <= 65535})
            with self.lock:
                if instance == self.instance:
                    self.rows.append(row)

        return observe

    async def transport(self, client, path, port, origin):
        instance = mmi_instance(path.parent)
        observer = self.connect(instance) if instance else None
        await bridge(client, path, port, origin, observe=observer)

    def snapshot(self):
        with self.lock:
            return dict(instance=self.instance, events=list(self.rows))


def vehicle_values(data):
    return (isinstance(data, dict) and isinstance(data.get("instance"), str)
            and re.fullmatch("[a-f0-9]{32}", data["instance"])
            and ("key" not in data or data["key"] in MFL_KEYS)
            and natural(data.get("seq")) and data["seq"] <= 0xffffffff
            and natural(data.get("speed_kmh")) and data["speed_kmh"] <= 300
            and natural(data.get("tach_rpm")) and data["tach_rpm"] <= 8000)


class Vehicle:
    """Only the SW0088 runner can enable simulated SPI inputs and acknowledge them."""

    def __init__(self, directory):
        self.directory = directory
        self.lock = threading.Lock()

    def read(self, name):
        try:
            data = json.loads(read_private(self.directory / name, 1024))
        except FileNotFoundError:
            return None
        if not vehicle_values(data) or not natural(data.get("host_us")):
            raise ValueError("Invalid vehicle state")
        return data

    def status(self):
        try:
            private_directory(self.directory)
            state = self.read("vehicle.json")
            if not state or not 0 <= host_us() - state["host_us"] <= MAX_AGE_US:
                return None
            result = {k: state[k] for k in ("instance", "seq", "speed_kmh", "tach_rpm")}
            if state.get("mfl") is True:
                result["mfl"] = True
                if "key" in state:
                    result["key"] = state["key"]
            pending = self.read("vehicle-request.json")
            if (pending and pending["instance"] == state["instance"]
                    and pending["seq"] > state["seq"]):
                result["pending"] = pending["seq"]
                result["expired"] = host_us() - pending["host_us"] > MAX_AGE_US
            return result
        except (ValueError, OSError):
            return None

    def send(self, data):
        if not vehicle_values(data) or set(data) - {"instance", "seq", "speed_kmh", "tach_rpm", "key"}:
            raise ValueError("Invalid vehicle request")
        with self.lock:
            state = self.status()
            if (not state or state["instance"] != data["instance"] or state["seq"] != data["seq"]
                    or ("pending" in state and not state["expired"])):
                return None
            # A wheel press must not also move a gauge, even from a second tab.
            if "key" in data and (not state.get("mfl") or
                                  any(state[k] != data[k] for k in ("speed_kmh", "tach_rpm"))):
                return None
            seq = state.get("pending", state["seq"]) + 1
            if seq > 0xffffffff:
                raise ValueError("Vehicle sequence exhausted")
            request = {**data, "seq": seq, "host_us": host_us()}
            replace_private(self.directory / "vehicle-request.json", json.dumps(request).encode())
            return seq


class ClusterOutput:
    """Sample the latest live BrowserFpk surface at 10 Hz. Never replay a previous VM."""

    def __init__(self, directory):
        self.directory = directory
        self.lock = threading.Lock()
        self.instance = self.writer = self.hmi = None
        self.received = 0
        self.video = None
        self.video_received = 0
        self.video_capture = 0

    def accept(self, instance, layout, pixels):
        with self.lock:
            if instance != mmi_instance(self.directory):
                return False
            publish_annotations(self.directory, instance, layout, pixels)
            hmi = pixels[:ANNOTATION_BYTES]
            if self.video and (self.instance != instance or hmi != self.hmi):
                self.drop_video()
            if self.instance != instance:
                self.instance, self.writer = instance, None
                self.video_capture = 0
            self.hmi = hmi
            self.received = time.monotonic_ns() // 1000
            return True

    def drop_video(self):
        self.video = None
        (self.directory / "cluster-video.bgrx").unlink(missing_ok=True)

    def picture(self, instance, annotation, screen, digest, data):
        """Bind the optional BrowserFpk raster to one session and its exact V2 annotation."""
        if data and (not digest or len(data) != FRAME_BYTES or data[3::4].count(0) != WIDTH * HEIGHT
                     or hashlib.sha256(data).hexdigest() != digest):
            raise ValueError("Invalid BGRX surface")
        with self.lock:
            now = time.monotonic_ns() // 1000
            if (self.instance != instance or instance != mmi_instance(self.directory)
                    or not self.hmi or now - self.received > MAX_AGE_US
                    or hashlib.sha256(self.hmi).hexdigest() != annotation):
                return False
            if digest is None:
                self.drop_video()
                return True
            if not data:
                # Heartbeats only extend liveness. They cannot relabel a screen,
                # refresh its acquisition time, or revive a stale capture.
                if (not self.video or self.video["video_sha256"] != digest
                        or self.video["video_screen"] != screen or now - self.video_received > MAX_AGE_US):
                    return False
                self.video_received = now
                return True
            if not self.video or self.video["video_sha256"] != digest:
                private_directory(self.directory)
                replace_private(self.directory / "cluster-video.bgrx", data)
            self.video_capture += 1
            self.video = dict(video_source="BrowserFpk", video_screen=screen,
                              video_sha256=digest, video_format="BGRX",
                              video_width=WIDTH, video_height=HEIGHT,
                              video_capture=self.video_capture, video_host_us=host_us())
            self.video_received = now
            return True

    def clear(self):
        if self.hmi is None:
            return
        private_directory(self.directory)
        for name in ("cluster.json", "cluster.rgbx", "fpk.json", "fpk.rgb"):
            (self.directory / name).unlink(missing_ok=True)
        self.drop_video()
        self.hmi = None

    def sample(self):
        from mmi_j285_fpk import Compositor

        with self.lock:
            if self.hmi is None:
                return
            if (self.instance != mmi_instance(self.directory)
                    or time.monotonic_ns() // 1000 - self.received > MAX_AGE_US):
                self.clear()
                return
            if self.writer is None:
                self.writer = Compositor()
            pixels, dm = self.writer.compose(self.hmi)
            if self.instance != mmi_instance(self.directory):
                self.clear()
                return
            header = dict(source="P3853", hmi="BrowserFpk", dm="mcp_displaymanager",
                          width=WIDTH, height=2, format="RGBX", instance=self.instance,
                          frame=self.writer.frame, hmi_counter=self.hmi[3], dm_counter=dm[3],
                          host_us=host_us(),
                          sha256=hashlib.sha256(pixels).hexdigest())
            private_directory(self.directory)
            if self.video:
                if time.monotonic_ns() // 1000 - self.video_received > MAX_AGE_US:
                    self.drop_video()
                else:
                    header.update(self.video, video_frame=header["frame"])
            replace_private(self.directory / "cluster.rgbx", pixels)
            replace_private(self.directory / "cluster.json", json.dumps(header).encode())


class Frames:
    """The producer replaces the BGRX file first, then its identifying manifest."""

    def __init__(self, directory):
        self.directory = directory
        self.lock = threading.Lock()
        self.previous = self.image = None

    def metadata(self):
        info = json.loads(read_private(self.directory / "current.json", 4096))
        if not isinstance(info, dict):
            raise ValueError("Missing video metadata")
        source, frame, stamp, digest = (info.get(k) for k in ("category", "frame", "monotonic_us", "sha256"))
        plane = info.get("plane")
        if (source not in ("HYBRID", "NATIVE") or not natural(frame) or not natural(stamp)
                or plane not in (None, "A1")
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError("Invalid video metadata")
        if not 0 <= time.monotonic_ns() // 1000 - stamp <= MAX_AGE_US:
            raise TimeoutError("No current video")
        return source, frame, stamp, digest, plane

    def read(self, after):
        with self.lock:
            private_directory(self.directory)
            # A request can land between the two atomic renames. Only publish
            # a matching pair, even if a faster producer skips a frame.
            for _ in range(3):
                key = source, frame, stamp, digest, plane = self.metadata()
                if key == self.previous:
                    break
                pixels = read_private(self.directory / "current.bgrx", FRAME_BYTES)
                if hashlib.sha256(pixels).hexdigest() != digest:
                    continue
                self.image = bitmap(pixels)
                self.previous = key
                break
            else:
                raise ValueError("Frame and metadata differ")
            token = f"{source}-{plane or 'unknown'}-{frame}-{stamp}-{digest}"
            return key, token, self.image if token != after else None


def replay_image(path, digest):
    """Validate the RGB8, filter-zero PNGs emitted by mmi_j285_angle.png."""
    data = read_private(path, FRAME_BYTES)
    if (data[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            or data[16:29] != struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0)
            or data[37:41] != b"IDAT" or len(data) != int.from_bytes(data[33:37], "big") + 57
            or data[-12:] != b"\0\0\0\0IEND\xaeB\x60\x82"
            or zlib.crc32(data[12:29]) != int.from_bytes(data[29:33], "big")
            or zlib.crc32(data[37:-16]) != int.from_bytes(data[-16:-12], "big")):
        raise ValueError("Unexpected replay image format")
    stride = WIDTH * 3 + 1
    decoder = zlib.decompressobj()
    rows = decoder.decompress(data[41:-16], stride * HEIGHT + 1)
    if (not decoder.eof or decoder.unused_data or len(rows) != stride * HEIGHT or any(rows[::stride])):
        raise ValueError("Invalid replay pixel data")
    # glReadPixels hashes planar RGB starting with the bottom row.
    rgb = b"".join(rows[i+1:i+stride] for i in reversed(range(0, len(rows), stride)))
    if hashlib.sha256(rgb[::3] + rgb[1::3] + rgb[2::3]).hexdigest() != digest:
        raise ValueError("Replay image differs from the recorded frame")
    return data


def capture_files(name):
    if not name:
        return [], {}
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,51}/[a-zA-Z0-9_-]{1,51}", name):
        raise ValueError("Use a run and replay folder below research-0088/runs")
    folder = ROOT / "runs" / name
    if folder.resolve(strict=True) != folder.absolute():
        raise ValueError("Invalid replay folder")
    doc = json.loads(read_private(folder / "replay.json", 1 << 20))
    if (not isinstance(doc, dict) or doc.get("category") != "HYBRID"
            or doc.get("source") != "SW0088 GLES command replay"
            or not isinstance(doc.get("frames"), list) or not 1 <= len(doc["frames"]) <= 256):
        raise ValueError("Expected an SW0088 replay")
    rows, images = [], {}
    total = 0
    for i, item in enumerate(doc["frames"], 1):
        filename = f"replay-{i:04d}.png"
        if (not isinstance(item, dict) or item.get("file") != filename or item.get("result") != 1
                or not natural(item.get("draws")) or not natural(item.get("lit")) or item["lit"] > WIDTH * HEIGHT):
            raise ValueError("Invalid captured frame")
        data = replay_image(folder / filename, item.get("sha256_planar_rgb"))
        total += len(data)
        if total > 64 << 20:
            raise ValueError("Select a shorter capture")
        url = "/x86/" + filename
        images[url] = data
        rows.append({"url": url, "frame": i, "draws": item["draws"], "lit": item["lit"]})
    return rows, images


def lit_pixels(raw):
    """Count B|G|R while ignoring the unused byte of each BGRX pixel."""
    if len(raw) != FRAME_BYTES:
        raise ValueError("Invalid A1 frame size")
    union = 0
    for channel in range(3):
        union |= int.from_bytes(raw[channel::4], "little")
    return WIDTH * HEIGHT - union.to_bytes(WIDTH * HEIGHT, "little").count(0)


def recorded_inputs(folder, published):
    """A plateau file contains the last sample for its command sequence."""
    try:
        log = json.loads(read_private(folder / "plateaus.json", 2 << 20))
    except FileNotFoundError:
        return {}
    if not isinstance(log, list):
        raise ValueError("Invalid recorded input log")
    last = {}
    for entry in log:
        state = entry.get("state") if isinstance(entry, dict) else None
        if not vehicle_values(state) or not natural(entry.get("frame")):
            raise ValueError("Invalid recorded input")
        last[state["seq"]] = entry
    inputs = {}
    for seq, entry in last.items():
        frame = entry["frame"]
        source = published.get(frame)
        if not source or any(source.get(k) != entry.get(k) for k in ("category", "plane", "sha256", "monotonic_us")):
            raise ValueError("Input sample does not match the published A1 frame")
        path = folder / f"plateau-{seq}.bgrx"
        if hashlib.sha256(read_private(path, FRAME_BYTES)).hexdigest() != source["sha256"]:
            raise ValueError("Recorded input image differs from the original A1 frame")
        state = entry["state"]
        inputs[frame] = (path, {k: state[k] for k in ("seq", "speed_kmh", "tach_rpm", "key") if k in state})
    return inputs


def published_scans(folder, rows, images):
    """Join saved A1 transitions and sampled inputs without inventing missing frames."""
    try:
        log = json.loads(read_private(folder / "published.json", 8 << 20))
    except FileNotFoundError:
        return
    if not isinstance(log, list):
        raise ValueError("Invalid A1 publication log")
    published = {}
    for record in log:
        if (not isinstance(record, dict) or not natural(record.get("frame"))
                or not natural(record.get("host_us")) or not isinstance(record.get("sha256"), str)):
            raise ValueError("Invalid A1 publication")
        if record.get("plane") == "A1" and record.get("category") in ("HYBRID", "NATIVE"):
            published[record["frame"]] = record
    inputs = recorded_inputs(folder, published)
    known = {row["sha256"]: row for row in rows}
    initial = {row["frame"]: row for row in rows}
    for frame, record in published.items():
        sha = record["sha256"]
        path, state = inputs.get(frame, (None, None))
        if frame in initial:
            if state:
                if initial[frame]["sha256"] != sha:
                    raise ValueError("Two different A1 images for a single frame")
                initial[frame]["vehicle"] = state
            continue
        if not state and (frame < rows[-1]["frame"] or rows[-1]["sha256"] == sha):
            continue
        if sha in known:
            if not state and record is not log[-1]:
                continue
            url, lit = known[sha]["url"], known[sha]["lit"]
        else:
            if not path:
                path = folder / f"live-{frame:06}.bgrx"
                if not path.exists():
                    path = folder / f"late-{frame}.bgrx"
                    if not path.exists():
                        continue
            raw = read_private(path, FRAME_BYTES)
            if len(known) >= 128 or hashlib.sha256(raw).hexdigest() != sha:
                raise ValueError("A1 capture disagrees with the publication log")
            url = f"/x86/recording-{frame}.bmp"
            images[url] = path, sha
            lit = lit_pixels(raw)
        row = dict(url=url, frame=frame, lit=lit, sha256=sha, host_us=record["host_us"])
        if state:
            row["vehicle"] = state
        known[sha] = row
        rows.append(row)
    rows.sort(key=lambda row: row["frame"])
    for ordinal, row in enumerate(rows, 1):
        row.setdefault("index", ordinal)


def scan_files(name):
    """Keep A1 dumps independent of the GLES replay, including the frame IDs."""
    if not name:
        return [], {}
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,51}", name):
        raise ValueError("Use a single A1 run below research-0088/runs")
    folder = ROOT / "runs" / name
    if folder.resolve(strict=True) != folder.absolute():
        raise ValueError("Invalid A1 run folder")
    run = json.loads(read_private(folder / "run.json", 1 << 20))
    if (not isinstance(run, dict) or not isinstance(run.get("sha256"), dict)
            or not {"stage.initrd", "stage.elf", "mmi_j285_lab.py"} <= run["sha256"].keys()):
        raise ValueError("Expected an SW0088 guest run")
    log = read_private(folder / "qemu.log", 64 << 20)
    pattern = (rb"^APL scan scan-(\d{2})\.bgrx tick=(\d+) frame=(\d+) us=(\d+) "
               rb"live=[0-9a-f]{8} draws=(\d+) different=(\d+)$")
    rows, images = [], {}
    for match in re.finditer(pattern, log, re.M):
        index, tick, frame, host, draws, different = map(int, match.groups())
        if (len(rows) >= 8 or index < 1 or not all(map(natural, (tick, frame, draws)))
                or (rows and (rows[-1]["tick"] >= tick or rows[-1]["index"] >= index))):
            raise ValueError("Invalid A1 sequence")
        path = folder / f"scan-{index:02d}.bgrx"
        raw = read_private(path, FRAME_BYTES)
        url = f"/x86/scan-{index:02d}.bmp"
        lit = lit_pixels(raw)
        first = int.from_bytes(raw[:3], "little")
        changed = lit if not first else sum((p & 0xffffff) != first for p, in struct.iter_unpack("<I", raw))
        if changed != different or not changed:
            raise ValueError("A1 pixels disagree with the display log")
        sha = hashlib.sha256(raw).hexdigest()
        images[url] = path, sha
        rows.append(dict(url=url, index=index, frame=frame, tick=tick, draws=draws, lit=lit, sha256=sha, host_us=host))
    if not rows:
        raise ValueError("No recorded A1 transitions in this run")
    published_scans(folder, rows, images)
    return rows, images


class PlaneUnavailable(Exception):
    """The selected A1 sample no longer matches the original recording."""


def make_view(directory, capture, scan=None, *, fpk_video=False):
    frames = Frames(directory)
    rows, images = capture_files(capture)
    names = [scan] if isinstance(scan, str) else (scan or [])
    if len(set(names)) != len(names):
        raise ValueError("List an A1 run only once")
    scan = names[0] if names else None
    scans, planes = scan_files(scan)
    extras = {}
    for name in names[1:]:
        items, paths = scan_files(name)
        prefix = f"/x86/runs/{name}"
        extras[name] = [dict(item, url=prefix + item["url"]) for item in items]
        planes.update({prefix + path: source for path, source in paths.items()})

    class Viewer(RadioView):
        view_port = 3857
        ws_port = 14717
        output = ClusterOutput(directory)
        vehicle = Vehicle(directory)
        trace = KombiTrace()

        def panel(self, key="status"):
            if key != "status":
                return {"queued": False}
            instance = mmi_instance(directory)
            if instance is None:
                return {"available": False}
            return {"available": True, "instance": instance, "media": (directory / "media.sock").is_socket(),
                    "fpkVideo": fpk_video}

        def document(self, path):
            if path == "/":
                return (TOOLS / "mmi_j285_viewer.html").read_bytes(), "text/html; charset=utf-8"
            if path == "/display":
                return super().document("/")
            if fpk_video and path == "/x86/browser-fpk.js":
                return (TOOLS / "mmi_j285_video.js").read_bytes(), "text/javascript"
            if path == "/x86/info":
                info = {"capture": capture, "frames": rows, "scan": scan, "planes": scans,
                        "replays": extras, "mmi": self.panel(), "vehicle": self.vehicle.status()}
                return json.dumps(info).encode(), "application/json"
            if path == "/x86/vehicle":
                return json.dumps(self.vehicle.status()).encode(), "application/json"
            if path == "/x86/kombi":
                return json.dumps(self.trace.snapshot()).encode(), "application/json"
            if path in images:
                return images[path], "image/png"
            if path in planes:
                source, digest = planes[path]
                try:
                    raw = read_private(source, FRAME_BYTES)
                except (OSError, ValueError) as error:
                    raise PlaneUnavailable from error
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise PlaneUnavailable
                return bitmap(raw), "image/bmp"
            return super().document(path)

        def receive_video(self, length):
            instance = self.headers.get("X-J285-Instance")
            annotation = self.headers.get("X-FPK-Annotation", "")
            digest = self.headers.get("X-FPK-Video")
            screen = self.headers.get("X-FPK-Screen", "")
            if (not instance or self.headers.get_content_type() != "application/octet-stream"
                    or length not in ("0", str(FRAME_BYTES)) or not re.fullmatch("[0-9a-f]{64}", annotation)
                    or (digest is None and (length != "0" or screen))
                    or (digest is not None and (not re.fullmatch("[0-9a-f]{64}", digest)
                        or not re.fullmatch(r"[A-Z0-9_*-]{1,80}", screen)))):
                return self.send_error(400)
            try:
                self.connection.settimeout(2)
                data = self.rfile.read(int(length))
                if len(data) != int(length):
                    return self.send_error(400)
                if not self.output.picture(instance, annotation, screen, digest, data):
                    return self.send_error(409)
            except ValueError:
                return self.send_error(400)
            except OSError:
                return self.send_error(503)
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def do_POST(self):
            is_video = fpk_video and self.path == "/x86/video"
            if not is_video and self.path not in ("/x86/annotations", "/x86/vehicle"):
                return super().do_POST()
            is_vehicle = self.path == "/x86/vehicle"
            if (not self.local_control() or self.headers.get("X-MMI-Control") != ("vehicle" if is_vehicle else "fpk")
                    or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                return self.send_error(403)
            length = self.headers.get("Content-Length", "")
            if is_video:
                return self.receive_video(length)
            if is_vehicle:
                if (not re.fullmatch("[1-9][0-9]{0,2}", length)
                        or self.headers.get_content_type() != "application/json"):
                    return self.send_error(400)
                try:
                    self.connection.settimeout(2)
                    body = self.rfile.read(int(length))
                    if len(body) != int(length):
                        return self.send_error(400)
                    seq = self.vehicle.send(json.loads(body))
                except ValueError:
                    return self.send_error(400)
                except OSError:
                    return self.send_error(503)
                if seq is None:
                    return self.send_error(409)
                self.send_response(202)
                self.send_header("X-Vehicle-Seq", str(seq))
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            layout = self.headers.get("X-FPK-Layout", "")
            instance = self.headers.get("X-J285-Instance")
            if (not re.fullmatch("[1-9][0-9]{0,4}", length) or int(length) > ANNOTATION_BYTES * 2
                    or len(layout) > 96 or not instance or self.headers.get_content_type() != "application/octet-stream"):
                return self.send_error(400)
            try:
                self.connection.settimeout(2)
                data = self.rfile.read(int(length))
                if len(data) != int(length):
                    return self.send_error(400)
                if not self.output.accept(instance, json.loads(layout), data):
                    return self.send_error(409)
            except ValueError:
                return self.send_error(400)
            except OSError:
                return self.send_error(503)
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def do_HEAD(self):
            try:
                return super().do_HEAD()
            except PlaneUnavailable:
                self.send_error(503, "A1 frame unavailable")

        def do_GET(self):
            if self.path != "/x86/current.bmp":
                return self.do_HEAD()
            if (self.headers.get("Host") not in {f"localhost:{self.view_port}", f"127.0.0.1:{self.view_port}"}
                    or self.headers.get("X-MMI-Frame") != "J285"
                    or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                return self.send_error(403)
            body, token = None, None
            try:
                key, token, body = frames.read(self.headers.get("X-J285-After"))
                state = "frame" if body else "unchanged"
            except FileNotFoundError:
                state = "waiting"
            except TimeoutError:
                state = "stale"
            except (OSError, ValueError):
                state = "unavailable"
            self.send_response(200 if body else 204)
            self.send_header("X-J285-State", state)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            if token:
                self.send_header("X-J285-Token", token)
                self.send_header("X-J285-Source", key[0])
                self.send_header("X-J285-Frame", str(key[1]))
                self.send_header("X-J285-Time", str(key[2]))
                if key[4]:
                    self.send_header("X-J285-Plane", key[4])
            if body:
                self.send_header("Content-Type", "image/bmp")
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    return Viewer


async def keep_open(http):
    output = http.RequestHandlerClass.output
    due = time.monotonic()
    try:
        while True:
            try:
                output.sample()
            except (OSError, ValueError) as error:
                print(f"FPK composition stopped: {error}", file=sys.stderr, flush=True)
                with output.lock:
                    output.clear()
            due = max(due + 0.1, time.monotonic())
            await asyncio.sleep(due - time.monotonic())
    finally:
        with output.lock:
            output.clear()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--capture", metavar="RUN/FOLDER", help="Offer an explicitly labelled recorded replay")
    parser.add_argument("--scan", metavar="RUN", action="append", help="Offer a saved SW0088 A1 sequence (repeatable)")
    parser.add_argument("--fpk-video", action="store_true", help="Allow the paired BrowserFpk video source with fpk=1&video=1")
    parser.add_argument("--player", metavar="COMMAND", nargs="+",
                        help="Use the paired SW0088 guest: status, usb 1..10, fm 1..3, play, pause, next, prev, seek SEC")
    parser.add_argument("--instance", help="Require a specific paired MMI instance for --player")
    args = parser.parse_args()
    os.umask(0o077)
    directory = ROOT / "live"
    if args.player:
        if args.capture or args.scan or args.fpk_video:
            parser.error("--player cannot start a second viewer")
        if sum(arg.split("=", 1)[0] == "--player" for arg in sys.argv[1:]) != 1:
            parser.error("Use a single player command")
        private_directory(directory)
        action, number = parse_player(args.player)
        instance = args.instance if args.instance is not None else mmi_instance(directory)
        asyncio.run(paired_player(directory, instance, action, number))
        return
    if args.instance is not None:
        parser.error("--instance requires --player")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_directory(directory)
    view = make_view(directory, args.capture, args.scan, fpk_video=args.fpk_video)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    asyncio.run(server(directory, None, view=view, port=view.view_port, monitor=keep_open,
                       transport=view.trace.transport))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError, zlib.error) as error:
        sys.exit(str(error))
