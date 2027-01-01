"""Loopback viewer for the local IVI ramdisk and its optional PC display peer."""
from http.client import HTTPException, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from functools import lru_cache
import gzip
import hashlib
import json
import mimetypes
import os
import re
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

RAMDISK = Path(__file__).resolve().parents[1] / ".local-mmi/ivi.cpio"
ADDRESS = ("127.0.0.1", 3853)
PANEL = RAMDISK.parent / "backend/cluster.sock"
USB = PANEL.with_name("usb.sock")
SAMPLES = {"TRACK.WAV", *(f"TRACK{n:02}.WAV" for n in range(2, 11))}
WHEEL = {name + size for name in ("BC", "Audio", "Phone", "Navi") for size in ("1", "2")}
DRIVE_SLOTS = threading.BoundedSemaphore(4)
MAP_FILES = {
    "/osm": ("mmi_osm.html", "text/html; charset=utf-8"),
    "/osm/route.js": ("mmi_osm_route.js", "text/javascript"),
    "/osm/leaflet.js": ("vendor/leaflet/leaflet.js", "text/javascript"),
    "/osm/leaflet.css": ("vendor/leaflet/leaflet.css", "text/css"),
    "/osm/LICENSE": ("vendor/leaflet/LICENSE", "text/plain; charset=utf-8"),
}


SCENES = {
    "/j285/scene": ("AU651_Tubes", "838d6c4794b8078f4f125c506ab18d30b10783ae1daea646fec13dc754c01dfa"),
    "/j285/digital": ("DigitalDisplays", "8432e91991393e2a0b689d93730337ec5cdfa1ae22e2962e423675637febc45c"),
    "/j285/board": ("BoardComputer", "1cc7ea6e22c0e6bc502494c949744047dad6fc33cc399b89fe30f7af2cae5646"),
    "/j285/status": ("StatusBar", "1aeca78f2d2b1144269392d99d1159c131d935795734e084f614cb9dae148ad7"),
    "/j285/tabs": ("TabBar", "39ee0e6c596367746a2437b3a0cedec5d0ad0fd9d0eceb968844a2bda1287caf"),
    "/j285/logo": ("Logo", "298cf35d9e35d76117cb10a9f2f260a356066c95710c2684fb33bcedf8253bc2"),
    "/j285/sportback": ("A3_Sportback_CarOutline", "0738f6ff5ddb5573ad7bdd9f05fc89595e295c67a3f71240fa2d9770a61290c3"),
    "/j285/sedan": ("A3_Limo_CarOutline", "d5279d656ad87c8c6814ee72bedb2ce2159ac9690bb9d052a2d60a7513ae366a"),
}


@lru_cache(maxsize=len(SCENES))
def cluster_scene(path):
    # This player understands the exact AU651 graph in SW 0088. Never serve
    # arbitrary files, other versions of the scene or externally supplied GLSL.
    from mmi_j285 import scene
    name, digest = SCENES[path]
    content = scene(name)
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError("Unsupported AU651 scene")
    return content


def select_encoding(header):
    weights = {}
    for token in header.lower().split(","):
        name, _, params = token.partition(";")
        try:
            weight = float(params.partition("=")[2]) if params else 1.0
        except ValueError:
            continue
        if 0 <= weight <= 1:
            weights[name.strip()] = weight
    compressed = weights.get("gzip", weights.get("*", 0))
    plain = weights.get("identity", 0 if weights.get("*") == 0 else 1)
    if compressed and compressed >= plain:
        return "gzip"
    return "identity" if plain else None


def index_files(stream, app_paths=None):
    files = {}
    while True:
        header = stream.read(110)
        if len(header) != 110 or header[:6] != b"070701":
            raise ValueError("Invalid newc header")
        size = int(header[54:62], 16)
        mode = int(header[14:22], 16)
        length = int(header[94:102], 16)
        if not 1 <= length <= 4096:
            raise ValueError("Invalid filename length")
        name = stream.read(length)[:-1].decode()
        if name == "TRAILER!!!":
            return files
        offset = (stream.tell() + 3) & ~3
        stream.seek(offset + ((size + 3) & ~3))
        if mode & 0o170000 != 0o100000 or ".." in name.split("/"):
            continue
        for root in ("opt/hmi/ui/app/", "mnt/hmi_ui_res/"):
            if name.startswith(root):
                path = "/" + name[len(root):]
                files[path] = (offset, size)
                if app_paths is not None and root == "opt/hmi/ui/app/":
                    app_paths.add(path)


def app_file(endpoint, path, expected):
    # Forward only a known app path, never request headers or URLs from the user.
    # During guest boot or after shutdown the same files remain in the ramdisk.
    if not endpoint.is_socket():
        return None
    try:
        with socket.socket(socket.AF_UNIX) as upstream:
            upstream.settimeout(3)
            upstream.connect(str(endpoint))
            request = f"GET {quote(path)} HTTP/1.1\r\nHost: localhost:8080\r\nConnection: close\r\n\r\n"
            upstream.sendall(request.encode("ascii"))
            with HTTPResponse(upstream) as response:
                response.begin()
                if response.status != 200:
                    return None
                data = response.read(len(expected) + 1)
                if data != expected:
                    raise ValueError("Unexpected content from P3853 FileserverApplication")
                return data
    except (OSError, HTTPException):
        return None


class View(BaseHTTPRequestHandler):
    ws_port = 14713
    view_port = ADDRESS[1]
    map_port = None
    scene_only = False

    def log_request(self, code="-", size="-"):
        if self.path != "/cluster" and not self.path.startswith("/osm/drive/"):
            super().log_request(code, size)

    def panel(self, key="status"):
        # The peer owns the state for exactly one boot. No saved replies.
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(0.75)
            try:
                conn.connect(str(PANEL))
                conn.sendall(key.encode())
                with conn.makefile("rb") as stream:
                    return json.loads(stream.read(1024))
            except (OSError, ValueError):
                return {"available": False, "ready": False}

    def local_control(self):
        host = self.headers.get("Host")
        port = self.map_port if self.map_port and self.path in {"/osm/route", "/osm/search"} else self.view_port
        return (self.server.server_port == port
                and host in {f"localhost:{port}", f"127.0.0.1:{port}"}
                and self.headers.get("Origin") == f"http://{host}"
                and "Transfer-Encoding" not in self.headers
                and len(self.headers.get_all("Content-Length", [])) <= 1)

    def do_POST(self):
        if not self.local_control():
            self.send_error(403)
            return
        if self.path in {"/osm/route", "/osm/search"}:
            return self.map_request()
        if self.headers.get("X-MMI-Control") != "wheel" or self.headers.get("Content-Length", "0") != "0":
            self.send_error(403)
            return
        prefix = "/cluster/"
        if not self.path.startswith(prefix) or self.path[len(prefix):] not in WHEEL:
            self.send_error(404)
            return
        result = self.panel(self.path[len(prefix):])
        self.send_response(202 if result.get("queued") else 503)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def map_request(self):
        import mmi_routes

        length = self.headers.get("Content-Length", "")
        if (self.headers.get("X-MMI-Control") != "osm"
                or self.headers.get_content_type() != "application/json"
                or not re.fullmatch(r"[1-9][0-9]{0,3}", length) or int(length) > 1024):
            self.send_error(400)
            return
        self.connection.settimeout(4)
        try:
            payload = json.loads(self.rfile.read(int(length)))
            if not mmi_routes.available():
                result = {"error": "no_graph"}
            elif self.path == "/osm/search":
                result = mmi_routes.search(payload)
            else:
                result = mmi_routes.calculate(payload)
        except (ValueError, RecursionError):
            self.send_error(400)
            return
        except (OSError, sqlite3.Error, subprocess.SubprocessError):
            result = {"error": "routing"}
        data = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def document(self, path):
        if path == "/osm/status" and self.server.server_port == self.view_port:
            from mmi_routes import available
            return json.dumps({"ready": available()}).encode(), "application/json"
        if path == "/cluster" and self.server.server_port == self.view_port:
            return json.dumps(self.panel()).encode(), "application/json"
        if (self.scene_only or self.server.server_port == self.view_port) and path == "/j285.js":
            return Path(__file__).with_name("mmi_j285.js").read_bytes(), "text/javascript"
        if (self.scene_only or self.server.server_port == self.view_port) and path == "/mmi_esel.js":
            return Path(__file__).with_name("mmi_esel.js").read_bytes(), "text/javascript"
        if path in MAP_FILES:
            relative, kind = MAP_FILES[path]
            return (Path(__file__).parent / relative).read_bytes(), kind
        if path == "/":
            return Path(__file__).with_name("mmi_display.html").read_bytes(), "text/html; charset=utf-8"
        return None

    def drive_cycle(self, trip=None):
        # A connection owns its clock. This never changes the independent
        # telemetry VM, the FPK serial link or another open display.
        from mmi_telemetry import CYCLE, TICK, Drive

        if (self.command != "GET" or self.headers.get("Accept") != "text/event-stream"
                or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
            self.send_error(403)
            return
        if not DRIVE_SLOTS.acquire(blocking=False):
            self.send_error(503)
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            drive = Drive()
            self.connection.settimeout(2)
            while True:
                delta = time.monotonic() - drive.started
                # The scene specifies the sweep in normalized units. Its timing
                # is a bench choice, within the first three stationary seconds.
                if trip is None:
                    data = drive.sample()
                    data["sweep"] = min(1, delta / 2.4)
                    data["done"] = delta >= CYCLE[-1][0]
                else:
                    data = trip.sample(delta)
                    data["sweep"] = 1
                self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
                if data["done"]:
                    break
                time.sleep(1 / 30 if data["sweep"] < 1 else TICK)
        except (ConnectionError, TimeoutError):
            pass
        finally:
            DRIVE_SLOTS.release()

    def usb_sample(self, name):
        # Forward byte ranges only for the fixed WAV catalog on the guest's FAT disk.
        if name not in SAMPLES or not self.panel().get("media"):
            self.send_error(404)
            return
        requested = self.headers.get("Range", "")
        if requested and not re.fullmatch(r"bytes=[0-9]{1,10}-[0-9]{0,10}", requested):
            self.send_error(416)
            return
        request = f"{self.command} /{name} HTTP/1.0\r\n"
        if requested:
            request += f"Range: {requested}\r\n"
        try:
            with socket.socket(socket.AF_UNIX) as upstream:
                upstream.settimeout(4)
                upstream.connect(str(getattr(self.server, "usb_socket", USB)))
                upstream.sendall((request + "\r\n").encode("ascii"))
                with HTTPResponse(upstream, method=self.command) as response:
                    response.begin()
                    if response.status == 416:
                        self.send_error(416)
                        return
                    size = int(response.getheader("Content-Length", "0"))
                    interval = response.getheader("Content-Range", "")
                    if (response.status not in (200, 206) or not 0 < size <= 4 * 1024 * 1024
                            or (response.status == 206 and not re.fullmatch(r"bytes [0-9]+-[0-9]+/[0-9]+", interval))):
                        raise ValueError("Invalid sample response")
                    data = response.read(size) if self.command == "GET" else None
                    if data is not None and len(data) != size:
                        raise ValueError("Incomplete audio")
        except (HTTPException, OSError, ValueError):
            self.send_error(503)
            return
        self.send_response(response.status)
        if response.status == 206:
            self.send_header("Content-Range", interval)
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if data is not None:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_HEAD(self):
        port = self.server.server_port
        if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self.send_error(403)
            return
        path = unquote(urlsplit(self.path).path)
        if path == "/j285/drive" and port == self.view_port:
            return self.drive_cycle()
        if port == self.view_port and re.fullmatch(r"/osm/drive/[a-f0-9]{32}", path):
            from mmi_routes import get_trip
            trip = get_trip(path.rsplit("/", 1)[1])
            if trip is None:
                self.send_error(410)
                return
            return self.drive_cycle(trip)
        if path in SCENES and (self.scene_only or port == self.view_port):
            if self.headers.get("X-MMI-Scene") != "AU651":
                self.send_error(403)
                return
            try:
                data = cluster_scene(path)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(data)
            return
        if path.startswith("/usb/") and port == self.view_port:
            return self.usb_sample(path[5:])
        vary = False
        source = None
        local = self.document(path)
        if local is not None:
            data, kind = local
            encoding = None
            size = len(data)
        else:
            # The P3853 title bar leaves an empty variant between "icons" and
            # "titelline". Only resolve this against the indexed firmware files.
            if path.startswith("/icons//") and path not in self.server.files:
                path = path.replace("/icons//", "/icons/", 1)
            if path not in self.server.files and path + ".gz" in self.server.files:
                path += ".gz"
            if path not in self.server.files:
                self.send_error(404)
                return
            offset, size = self.server.files[path]
            kind, encoding = mimetypes.guess_type(path)
            vary = encoding == "gzip"
            if vary:
                choice = select_encoding(",".join(self.headers.get_all("Accept-Encoding", [])))
                if choice is None:
                    self.send_error(406)
                    return
                if choice == "identity":
                    data = gzip.decompress(os.pread(self.server.disk.fileno(), size, offset))
                    size, encoding = len(data), None
            if self.command == "GET" and (not vary or encoding):
                data = os.pread(self.server.disk.fileno(), size, offset)
                if port == self.view_port and path in getattr(self.server, "app_paths", ()):
                    try:
                        native = app_file(self.server.app_socket, path, data)
                    except ValueError:
                        return self.send_error(502, "P3853 file mismatch")
                    source = "P3853-ramdisk"
                    if native is not None:
                        data, source = native, "P3853-FileserverApplication"
        self.send_response(200)
        if source:
            self.send_header("X-MMI-Source", source)
        self.send_header("Content-Type", kind or "application/octet-stream")
        if vary:
            self.send_header("Vary", "Accept-Encoding")
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Content-Length", str(size))
        if path == "/osm":
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; frame-ancestors 'self'; base-uri 'none'; "
                             "img-src 'self' data: https://tile.openstreetmap.org; font-src 'self'; connect-src 'self'; "
                             "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        else:
            media = "media-src 'self' https://*.rai.it; " if path in ("/", "/display") and port == self.view_port else ""
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'self'; "
                             f"{media}"
                             f"connect-src 'self' ws://127.0.0.1:{self.ws_port} ws://localhost:{self.ws_port}; "
                             "img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self' 'unsafe-inline'; object-src 'none'; form-action 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(data)

    do_GET = do_HEAD


if __name__ == "__main__":
    with RAMDISK.open("rb") as disk, ThreadingHTTPServer(ADDRESS, View) as server:
        server.disk = disk
        server.app_socket = PANEL.with_name("app.sock")
        server.app_paths = set()
        server.files = index_files(disk, server.app_paths)
        if "/index.html" not in server.files:
            raise ValueError("Missing Audi UI")
        print(f"{len(server.files)} UI resources", flush=True)
        server.serve_forever()
