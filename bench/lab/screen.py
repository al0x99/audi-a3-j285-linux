#!/usr/bin/env python3
"""Use the transferred viewer with the verified P3853 resources on Linux."""
import io
import json
import os
from pathlib import Path
import re
import sys
import threading
import time

from PIL import Image

from bench import LINUX, RUNS, VIEW, sha256
import browser
import playback
import replay
import scanout
import sync
import display_routine  # noqa: F401  replaces the wall clock limit of fpk.execute
import mmi_j285_fpk as fpk
import mmi_j285_viewer as viewer
import mmi_radio_menu as menu

BASE_VIEW = viewer.make_view
UI = Path(__file__).with_name("ui")


class DisplayTrace(viewer.KombiTrace):
    """Keep the original row and distinguish LastMode from the J285 request."""

    def __init__(self):
        super().__init__()
        self.lock = threading.RLock()

    def connect(self, instance):
        observe = super().connect(instance)

        def capture(outgoing, raw):
            with self.lock:
                previous = self.rows[-1] if self.rows else None
                observe(outgoing, raw)
                if outgoing or not self.rows or self.rows[-1] is previous:
                    return
                row = self.rows[-1]
                if (row["path"] != "/kombidisplayrequests" or row.get("type") != "actionResponse"
                        or row.get("statusCode") != 200):
                    return
                # The original observer has already validated size, JSON and route.
                body = json.loads(raw).get("body")
                data = body.get("data") if isinstance(body, dict) else body
                if not isinstance(data, list):
                    return
                row["display_count"] = len(data)
                row["display_items"] = [
                    {key: item[key] for key in ("sessionId", "context", "state", "style")
                     if type(item.get(key)) is int and -1 <= item[key] <= 65535}
                    if isinstance(item, dict) else None for item in data[:2]]

        return capture


def live_status(directory):
    """Keep A1 cadence separate from repeated scans of the same latch."""
    manifest = LINUX / "active.json"
    try:
        owner = json.loads(viewer.read_private(manifest, 4096))
        name, root = owner["run"], Path(owner["root"])
        if (not re.fullmatch(r"L[0-9]{3,5}", name) or root.parent != RUNS / name
                or not root.name.startswith("vm-") or root.resolve(strict=True) != root
                or type(owner["pid"]) is not int or not 1 <= owner["pid"] < 2**31):
            return {}
        os.kill(owner["pid"], 0)
        result = dict(run=name, profile=owner["profile"], scanout=scanout.sample(root, viewer.host_us()))
        if (directory / "r.sock").resolve() == root / "r.sock" and viewer.mmi_instance(root):
            result["mmi"] = True
            result["instance"] = viewer.mmi_instance(root)
            try:
                status = browser.driver(root, name, result["instance"])
                result["browser"] = {key: status.get(key) for key in
                                     ("active", "screen", "note", "reply", "driver", "available", "last_menu",
                                      "menu_waiting", "last_observation")}
                result["browser"]["host_us"] = viewer.host_us()
                try:
                    with browser.controls():
                        result["browser"]["reserved"] = False
                except BlockingIOError:
                    result["browser"]["reserved"] = True
            except (OSError, ValueError, KeyError, TypeError):
                pass
            try:
                link = json.loads(viewer.read_private(root / "fpk.json", 4096))
                if sync.valid_sample(link) and 0 <= viewer.host_us() - link["host_us"] < 2_500_000:
                    result["fpk"] = link
                    if all(link[side]["display"] for side in sync.SIDES):
                        result["paired_context"] = sync.paired_context(link)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if json.loads(viewer.read_private(manifest, 4096)) == owner:
            return result
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


class CompressedPlane:
    def __init__(self, directory):
        self.frames = viewer.Frames(directory)
        self.lock = threading.Lock()
        self.sha = None
        self.image = None
        self.samples = 0
        self.converted = 0
        self.last_ms = 0

    def read(self, token):
        with self.lock:
            key, stamp, body = self.frames.read(token)
            if body is None:
                return key, stamp, None
            self.samples += 1
            if key[3] != self.sha:
                start = time.monotonic_ns()
                frame = Image.frombytes("RGB", (1920, 720), body[54:], "raw", "BGRX")
                output = io.BytesIO()
                frame.save(output, "PNG", compress_level=1)
                self.image = output.getvalue()
                self.sha = key[3]
                self.last_ms = round((time.monotonic_ns() - start) / 1e6, 2)
                self.converted += 1
            return key, stamp, self.image


def linux_view(directory, *args, **kwargs):
    from projection import PLAYER_DOM, PLAYER_TILE, PLAYER_TIMING, PlayerOutput, browser_module, decode_raster
    base = BASE_VIEW(directory, *args, **kwargs)
    plane = CompressedPlane(directory)

    class LinuxView(base):
        output = PlayerOutput(directory, base.vehicle)

        def receive_video(self, length):
            self.output.request.stamp = self.headers.get("X-Lab-Projection")
            if PLAYER_TIMING and self.output.request.stamp:
                self.player_start_us = viewer.host_us()
            source = self.rfile
            try:
                encoding = self.headers.get("X-Lab-Raster")
                if encoding is not None:
                    tile = PLAYER_TILE and encoding == "bgr-deflate"
                    screen = self.headers.get("X-FPK-Screen", "")
                    native = (PLAYER_DOM and encoding == "dom-deflate" and self.output.request.stamp is None
                              and (screen == "RADIO_FPK_PLAYER" or screen.startswith("MEDIA_FPK_PLAYER_")))
                    projected = (encoding == "deflate" or tile) and self.output.request.stamp
                    if (not (native or projected)
                            or self.headers.get("X-Lab-Player") != viewer.mmi_instance(directory)
                            or not re.fullmatch(r"[1-9][0-9]{0,6}", length)
                            or int(length) > viewer.FRAME_BYTES):
                        return self.send_error(400)
                    self.connection.settimeout(2)
                    try:
                        body = source.read(int(length))
                        if len(body) != int(length):
                            return self.send_error(400)
                        self.rfile = io.BytesIO(decode_raster(body, tile=tile))
                    except (ValueError, OSError):
                        return self.send_error(400)
                    length = str(viewer.FRAME_BYTES)
                self.raster_bytes = length
                return super().receive_video(length)
            finally:
                self.rfile = source
                self.output.request.stamp = None

        def send_response(self, code, message=None):
            super().send_response(code, message)
            # receive_video sends 204 only after reading exactly this length
            # and accepting the raster or the zero-byte heartbeat.
            if code == 204 and self.command == "POST" and self.path == "/x86/video":
                self.send_header("X-FPK-Bytes", self.raster_bytes)
                self.send_header("X-FPK-Wire-Bytes", self.headers["Content-Length"])
                if PLAYER_TIMING and self.output.request.stamp:
                    self.send_header("X-Lab-Receiver-Us", f"{self.player_start_us},{self.output.request.accepted_us}")

        def send_header(self, keyword, value):
            if keyword == "Content-Security-Policy":
                value = value.replace("media-src 'self' https://*.rai.it", "media-src 'self'")
                value = value.replace(" https://tile.openstreetmap.org", "")
            super().send_header(keyword, value)

        def document(self, path):
            if (path == "/x86/browser-fpk.js" and kwargs.get("fpk_video")
                    and self.headers.get("X-Lab-Player")
                    and self.headers["X-Lab-Player"] == viewer.mmi_instance(directory)):
                compressed = self.headers.get("X-Lab-Transport") == "deflate"
                return browser_module(compressed=compressed).encode(), "text/javascript"
            if path == "/":
                raw, kind = super().document(path)
                replacements = {
                    b"waiting = true;": b"waiting = true; contexts.setAttribute('aria-busy', 'true');",
                    b"finally { waiting = false; }":
                        b"finally { waiting = false; contexts.removeAttribute('aria-busy'); }",
                    b"/x86/current.bmp": b"/x86/current.png",
                    b"item.frame + '.bmp'": b"item.frame + '.png'",
                    b"previous = item;": b"previous = item; image.dataset.source = item.source;",
                    b"const gen = ++epoch, frame = frames[i];":
                        b"const gen = ++epoch, frame = frames[i]; delete image.dataset.record;",
                    b"const detail = native ?":
                        b"if (native) image.dataset.record = JSON.stringify({run, frame:frame.frame, index:i+1});"
                        b" const detail = native ?",
                    b"advancing ? 'In diretta'": b"advancing ? 'Scansione'",
                    b"</style>": b'</style><link rel="stylesheet" href="/lab.css">',
                    b"</main>": (UI / "panel.html").read_bytes() + b'</main><script defer src="/lab.js"></script>',
                }
                # The off-screen FPK producer can skip decoding its own returned A1 preview.
                # This never affects the main viewer, the recorder or the FPK sample loop.
                if (kwargs.get("fpk_video") and self.headers.get("X-Lab-Preview") == "off"
                        and self.headers.get("X-Lab-Player")
                        and self.headers["X-Lab-Player"] == viewer.mmi_instance(directory)):
                    replacements[b"async function scan(gen) {"] = (
                        b"async function scan(gen) { if (mode === 'live') return;")
                for source, target in replacements.items():
                    if raw.count(source) != 1:
                        raise RuntimeError(f"Unexpected viewer layout at {source!r}")
                    raw = raw.replace(source, target)
                return raw, kind
            if path in ("/lab.js", "/lab.css", "/listen.js"):
                return (UI / path[1:]).read_bytes(), "text/css" if path.endswith(".css") else "text/javascript"
            if path == "/lab/playback":
                result = {"available": False}
                if (self.command == "GET" and self.headers.get("Sec-Fetch-Site", "same-origin") == "same-origin"
                        and self.headers.get("X-MMI-Frame") == "J285"):
                    try:
                        owner = json.loads(viewer.read_private(LINUX / "active.json", 4096))
                        if self.headers.get("X-J285-Instance") == viewer.mmi_instance(directory):
                            result = playback.current(Path(owner["root"]), owner["run"])
                    except (OSError, ValueError, KeyError, TypeError):
                        pass
                return json.dumps(result).encode(), "application/json"
            if path == "/lab/state":
                status = {"utc": int(time.time()), "encoding_ms": plane.last_ms,
                          "samples": plane.samples, "encoded": plane.converted}
                status.update(live_status(directory))
                if "run" not in status and (directory / "r.sock").is_socket():
                    if (directory / "r.sock").resolve().parent == LINUX / "runs/L001/bus":
                        status["run"] = "L001"
                return json.dumps(status).encode(), "application/json"
            return super().document(path)

        def do_POST(self):
            if self.path != "/lab/context":
                return super().do_POST()
            if (not self.local_control() or self.headers.get("X-MMI-Control") != "fpk"
                    or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                return self.send_error(403)
            size = self.headers.get("Content-Length", "")
            instance = self.headers.get("X-J285-Instance")
            if (not re.fullmatch(r"[1-9][0-9]?", size) or not instance
                    or self.headers.get_content_type() != "application/json"):
                return self.send_error(400)
            try:
                self.connection.settimeout(2)
                raw = self.rfile.read(int(size))
                data = json.loads(raw)
                if (len(raw) != int(size) or not isinstance(data, dict)
                        or set(data) != {"run", "menu"} or data["menu"] not in browser.MENUS):
                    return self.send_error(400)
            except (ValueError, OSError):
                return self.send_error(400)
            try:
                with browser.controls():
                    owner = json.loads(viewer.read_private(LINUX / "active.json", 4096))
                    if owner["run"] != data["run"] or instance != viewer.mmi_instance(directory):
                        return self.send_error(409)
                    requested_us = browser.select(owner, instance, data["menu"])
            except (ValueError, KeyError, OSError, TypeError):
                return self.send_error(409)
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-FPK-Requested-Us", str(requested_us))
            self.end_headers()

        def do_GET(self):
            if self.path not in ("/x86/current.png", "/lab/projection"):
                return super().do_GET()
            if (self.headers.get("Host") not in {f"localhost:{self.view_port}", f"127.0.0.1:{self.view_port}"}
                    or self.headers.get("X-MMI-Frame") != "J285"
                    or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                return self.send_error(403)
            if self.path == "/lab/projection":
                from projection import receive
                stamp, body = receive(directory, self.headers.get("X-J285-Instance"), self.vehicle)
                self.send_response(200 if body else 204)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                if body:
                    self.send_header("X-Lab-Projection", stamp)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    try:
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return
            body = stamp = None
            try:
                key, stamp, body = plane.read(self.headers.get("X-J285-After"))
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
            if stamp:
                for header, value in zip(("Token", "Source", "Frame", "Time", "Plane"),
                                         (stamp, key[0], key[1], key[2], key[4])):
                    self.send_header("X-J285-" + header, str(value))
            if body:
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    return LinuxView


def main():
    os.umask(0o077)
    viewer.ROOT = LINUX
    viewer.KombiTrace = DisplayTrace
    replay.install(viewer)
    viewer.TOOLS = VIEW
    viewer.make_view = linux_view
    fpk.MANAGER = LINUX / "assets/mcp_displaymanager"
    menu.RAMDISK = LINUX / "assets/display.cpio"
    if sha256(menu.RAMDISK) != "6249079d4dffaea85caa68e9c2bd4a027315a4e3f501cfc7688f8a0f2b135a3a":
        raise ValueError("Unverified display assets")
    if sha256(fpk.MANAGER) != fpk.MANAGER_SHA:
        raise ValueError("Unverified compositor")
    if not sys.argv[1:]:
        sys.argv.append("--fpk-video")
    viewer.main()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
