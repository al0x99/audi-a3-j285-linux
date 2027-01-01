"""Private, loopback-only browser console for a single Audi virtual lab."""
from collections import deque
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import time

from aiohttp import ClientError, ClientSession, web, WSMsgType
from lab.road_world import route
from . import evidence, session
from .build import HERE, LAB, PROJECT, require
from .wheel import KEYS, STEPS

WEB = HERE / "web"
ROAD = PROJECT / "lab/ui/road"
PHONE = PROJECT / "lab/phone"
FONT = PROJECT / "lab/phone/ui/fonts"
ORIGINAL = PROJECT / ".local-mmi/linux/qa/projection/L8554-tour"
# Closed synthetic runs only. Never serve a directory or discover phone windows implicitly.
CLIPS = {
    "/compact.mp4": (LAB / "sessions/20261229T174418110090Z/data/hybrid.mp4",
                      "dd7a399cf386a3422ac6dffad6eb58be04b7688a36f29405d5ad82c8737f5396"),
    "/compact.png": (LAB / "evidence/L9825/paired-32.png",
                      "05481c6dbed9076104b22bd8bb8bec91e32ae472ea7a5b710e97d4acdd79a4cf"),
    "/compact-a1.mp4": (LAB / "evidence/L9825/L9825.mp4",
                         "eaa75c7533bc5daa83f93ba6b7b0196a86aef8b5d8abf5bc5008385ef8f5171e"),
    "/compact-a1.png": (LAB / "evidence/L9825/live-1449.png",
                         "c10991b60f28a60adb0158757e09302aaa458a8bf16d7faed161fd490b262623"),
    "/drive.mp4": (LAB / "sessions/20261229T140842259811Z/data/hybrid.mp4",
                    "6e9ae5cc7366754298b0d2641df2753bae3b8b58172ffd560b18be031ea2ad8a"),
    "/drive.png": (LAB / "evidence/L9856/paired-100.png",
                    "c9eb419626ce0f928e008f7082cd4d7a2a7a9f09cdd6836c49f657f683f68036"),
    "/tour.mp4": (LAB / "sessions/20261229T131923071428Z/data/hybrid.mp4",
                   "f508686f63fc3ac7656e33675ddefab7add5353bdd12bcc8bf59fb8b5b75a4da"),
    "/tour.png": (LAB / "evidence/L9853/paired-70.png",
                   "f3e0c5be4f2a0b34f0ae84ed1cb603fa5320869694d7a9fc15fa7a5adcb74513"),
    "/hybrid.mp4": (LAB / "evidence/L9802/L9802.mp4",
                     "ba4f1a297d90043aa072e367776053c6be51e1bb5e6733863d56d093d5b33095"),
    "/hybrid.png": (LAB / "evidence/L9802/L9802-1445.png",
                     "e41e1ef7ec7aa665674c9a616362ea62d91f32039a52a177df93baeb21a045c2"),
}
FILES = {"/": WEB / "index.html", "/app.js": WEB / "app.js", "/lab.css": WEB / "lab.css",
         "/audio-worklet.js": WEB / "audio-worklet.js", "/apple-window.js": WEB / "apple-window.js",
         "/mark.svg": WEB / "mark.svg", "/concept.js": WEB / "concept.js",
         "/phone.json": PHONE / "route.json",
         **{"/" + name + ".json": PHONE / "packages" / (name + ".json") for name in ("due-archi", "orizzonte")},
         **{"/" + name: PHONE / "ui" / name for name in ("ultra.js", "screens.js", "world.js")},
         **{"/ui/fonts/" + file.name: file for file in FONT.glob("BarlowSemiCondensed-*.ttf")},
         "/main-pixel.mjs": HERE / "main-pixel.mjs", "/scene.js": ROAD / "scene.js",
         "/vendor/three.module.js": ROAD / "vendor/three.module.js",
         "/vendor/three.core.js": ROAD / "vendor/three.core.js", "/vendor/LICENSE": ROAD / "vendor/LICENSE",
         "/font.ttf": FONT / "BarlowSemiCondensed-Regular.ttf",
         "/semibold.ttf": FONT / "BarlowSemiCondensed-SemiBold.ttf", "/OFL.txt": FONT / "OFL.txt",
         "/audi.mp4": ORIGINAL / "a1.mp4", "/audi.png": ORIGINAL / "a1-002649.png",
         **{path: pair[0] for path, pair in CLIPS.items()}}
CONTROL = asyncio.Lock()
DESK = asyncio.Lock()
DRIVER = asyncio.Lock()
CALLS = {"call": (("idle",), "ringing"), "answer": (("ringing",), "active"),
         "hangup": (("ringing", "active"), "idle")}
WINDOW = web.AppKey("g04", object)


def access(port):
    hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}

    @web.middleware
    async def restrict(request, handler):
        if request.host not in hosts or request.headers.get("Sec-Fetch-Site", "none") not in {"none", "same-origin"}:
            raise web.HTTPForbidden()
        if request.method == "POST" or request.path in ("/stream", "/sound", "/plane", "/g04"):
            if request.headers.get("Origin") != "http://" + request.host:
                raise web.HTTPForbidden()
        return await handler(request)
    return restrict


async def headers(request, response):
    response.headers.update({
        "Content-Security-Policy": "default-src 'self'; connect-src 'self' ws://" + request.host
                                   + "; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
        "Cross-Origin-Resource-Policy": "same-origin", "Cache-Control": "no-store",
    })


@lru_cache(maxsize=32)
def checked_clip(path, expected, identity):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def available(url):
    path, expected = CLIPS[url]
    try:
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        return path.is_file() and not path.is_symlink() and checked_clip(path, expected, identity)
    except OSError:
        return False


async def recordings(request):
    def find():
        return [url for url in CLIPS if url.endswith(".mp4") and available(url) and available(url[:-4] + ".png")]
    return web.json_response(await asyncio.to_thread(find))


async def asset(request):
    file = FILES[request.path]
    if not file.is_file() or (request.path in CLIPS and not await asyncio.to_thread(available, request.path)):
        raise web.HTTPNotFound()
    return web.FileResponse(file)


def live_session():
    row = session.identity()
    if not row:
        return None
    live, directory = session.dirs(row)
    if (live / "control.sock").is_socket() and (live / "windows.json").is_file():
        state = session.file_json(live / "windows.json")
        if 0 <= time.monotonic_ns() - state["ns"] < 2_000_000_000:
            return row, live, directory
    return None


async def info(request):
    current = live_session()
    display = request.app.get(WINDOW)
    return web.json_response({"active": bool(current), "run": current[0]["run"] if current else None,
                              "g04": display.info() if display else None,
                              "audi": FILES["/audi.mp4"].is_file(), "hybrid": FILES["/hybrid.mp4"].is_file(),
                              "iphone": False, "ultra_official": False})


def plane_source(row):
    """Resolve only the named, session-owned emulation bench. No path from HTTP."""
    run = row.get("road_run") or row.get("a1_run")
    if not isinstance(run, str) or not re.fullmatch(r"L[0-9]{3,5}", run):
        return None
    root = PROJECT
    if "a1_run" in row:
        cell = row.get("a1_cell")
        if not isinstance(cell, str) or not re.fullmatch("[A-Z][A-Z0-9]{1,11}", cell):
            return None
        root = PROJECT.parent / "audi-a3-cells" / cell / "root"
    return run, root / ".local-mmi/linux"


def plane_read(base, expected, last):
    from lab import bench  # Sets the tool search path for the existing viewer.
    import mmi_j285_viewer as viewer
    from PIL import Image
    live = base / "live"
    viewer.private_directory(live)
    owner = viewer.read_private(base / "active.json", 4096)
    require(json.loads(owner)["run"] == expected, "A1 owner changed")
    source, frame, stamp, sha, plane = viewer.Frames(live).metadata()
    require(plane == "A1", "Unexpected plane")
    if last and (last["sha256"] == sha or frame <= last["frame"]):
        return None
    raw = viewer.read_private(live / "current.bgrx", viewer.FRAME_BYTES)
    if hashlib.sha256(raw).hexdigest() != sha:
        return None
    require(len(raw) == viewer.FRAME_BYTES and viewer.read_private(base / "active.json", 4096) == owner,
            "Unpaired A1 publication")
    png = BytesIO()
    Image.frombytes("RGB", (1920, 720), raw, "raw", "BGRX").save(png, "PNG", compress_level=1)
    payload = png.getvalue()
    return dict(source=source, run=expected, frame=frame, published_us=stamp, sha256=sha,
                png_sha256=hashlib.sha256(payload).hexdigest()), payload


async def plane(request):
    current = live_session()
    source = current and plane_source(current[0])
    if not source or request.query.get("session") != current[0]["run"]:
        raise web.HTTPConflict()
    name, base = source
    _, live, folder = current
    ws = web.WebSocketResponse(max_msg_size=256, heartbeat=10, compress=False)
    await ws.prepare(request)
    last = None
    with (folder / "data" / f"plane-{time.monotonic_ns()}.jsonl").open("xb", buffering=0) as log:
        try:
            while not ws.closed and (live / "control.sock").is_socket():
                try:
                    packet = await asyncio.to_thread(plane_read, base, name, last)
                except (KeyError, ValueError, OSError):
                    await asyncio.sleep(.075)
                    continue
                if not packet:
                    await asyncio.sleep(.016)
                    continue
                item, png = packet
                item["send_ns"] = time.monotonic_ns()
                await asyncio.wait_for(ws.send_bytes(session.encode(item) + png), 1)
                reply = await ws.receive_json(timeout=3)
                if reply != {"draw": item["frame"]}:
                    break
                log.write(session.encode(dict(item, ack_ns=time.monotonic_ns())))
                last = item
        except (ConnectionError, OSError, TypeError, ValueError):
            pass
    return ws


async def route_json(request):
    return web.json_response(route())


def validate(message):
    require(type(message) is dict, "Invalid command")
    op = message.get("op")
    allowed = {"drive": {"controls", "scenario_id"}, "cabin": {"controls"}, "media": {"action"}, "wheel": {"key", "level"},
               "scenario": {"name"}, "touch": {"x", "y"}, "check": set(), "snapshot": set(),
               "cluster_source": {"value"}, "sim_call": {"value"}}
    require(isinstance(op, str) and op in allowed and message.keys() - {"op"} <= allowed[op], "Unknown control")
    if op == "cluster_source":
        require(message.get("value") in ("map", "music", "instruments", "video"), "Unknown cluster source")
    elif op == "sim_call":
        require(isinstance(message.get("value"), str) and message["value"] in CALLS, "Unknown call command")
    elif op in ("drive", "cabin"):
        require(isinstance(message.get("controls"), dict), "Missing controls")
        if op == "drive":
            require(type(message.get("scenario_id")) is int, "Missing driving session")
    elif op == "touch":
        for key, size in (("x", 1280), ("y", 720)):
            require(type(message.get(key)) is int and 0 <= message[key] < size, "Invalid coordinates")
    elif op == "scenario":
        require(message.get("name") in ("park", "city", "highway", "manual"), "Unknown scenario")
    elif op == "media":
        require(message.get("action") in ("play", "pause", "toggle", "state"), "Unknown media action")
    elif op == "wheel":
        key = message.get("key")
        require(key in (*KEYS, *STEPS, "volume") and key != "voice", "Unknown input")
        if key == "volume":
            require(type(message.get("level")) is int and 0 <= message["level"] <= 40, "Invalid volume")
        else:
            require("level" not in message, "Unexpected level")


async def desk_control(row, op, value):
    """Confirm a simulated state transition separately from the pixels on A1."""
    require(row.get("road_manual") and re.fullmatch("L[0-9]{3,5}", row["road_run"]), "No manual drive")
    live, _ = session.dirs(row)
    vehicle = await asyncio.to_thread(session.vehicle_state, row, live)
    require(vehicle.get("host_control"), "No fresh host status")
    if value == "video":
        require(vehicle["vehicle"]["selector"] == "P" and vehicle["vehicle"]["speed_kmh"] == 0,
                "Park before selecting video")

    async def state(ws):
        async for message in ws:
            if message.type == WSMsgType.TEXT:
                item = message.json()
                if item["type"] == "state":
                    require(item["run"] == row["road_run"] and item["road"] and item["movie"]
                            and not item["offline"] and item["phone"], "Unrelated or idle simulator")
                    return item
        raise ValueError("Simulator disconnected")

    origin = "http://127.0.0.1:3858"
    async with asyncio.timeout(1.5), ClientSession() as client:
        async with client.ws_connect(origin + "/desk", origin=origin, max_msg_size=8 << 20) as ws:
            before = await state(ws)
            if value == "video":
                require(before["speed"] == 0, "Simulation is moving")
            if op == "sim_call":
                permitted, target = CALLS[value]
                require(before["call_state"] in permitted, "Invalid call transition")
                require(value != "call" or before["content"] != "instruments", "Select a simulated content page")
                sent = time.monotonic_ns()
                await ws.send_json(dict(type="act", value=value))
                seen = await state(ws)
                while seen["call_state"] != target:
                    seen = await state(ws)
                return dict(ok=True, event=op, run=row["road_run"], requested=value, before=before["call_state"],
                            call=target, sent_ns=sent, received_ns=time.monotonic_ns(), source="SIMULATED")
            sent = time.monotonic_ns()
            await ws.send_json(dict(type="content", value=value))
            seen = await state(ws)
            while seen["content"] != value:
                seen = await state(ws)
            return dict(ok=True, event="cluster_source", run=row["road_run"], requested=value,
                        shown=seen["shown"], sent_ns=sent, received_ns=time.monotonic_ns(), source="SIMULATED")


async def command(request):
    if request.content_type != "application/json" or request.headers.get("X-Audi-Lab") != "control":
        raise web.HTTPForbidden()
    try:
        message = await request.json()
        validate(message)
        desk = message["op"] in ("cluster_source", "sim_call")
        current = live_session()
        if not current or request.headers.get("X-Audi-Run") != current[0]["run"]:
            raise web.HTTPConflict()
        # The manual host has a separate socket and a short pedal lease.
        driver = current[0].get("road_manual") and message["op"] in ("scenario", "drive")
        lock = DESK if desk else DRIVER if driver else CONTROL
        if lock.locked():
            raise web.HTTPTooManyRequests()
        async with lock:
            if desk:
                result = await desk_control(current[0], message["op"], message["value"])
            else:
                result = await asyncio.to_thread(session.ask, message, current[0], 16)
            return web.json_response(result)
    except (ValueError, KeyError, TypeError, RecursionError):
        return web.json_response(dict(ok=False), status=400)
    except (OSError, ClientError):
        return web.json_response(dict(ok=False), status=503)


async def sound(request):
    current = live_session()
    if not current:
        raise web.HTTPConflict()
    stream, writer = await asyncio.open_unix_connection(current[1] / "monitor.sock")
    started = time.monotonic_ns()
    previous = sent = 0
    stalls = deque(maxlen=32)
    startup = [] if current[0].get("wayland_video") and os.getenv("A3_VIDEO_AUDIO_TRACE") == "1" else None
    try:
        ws = web.WebSocketResponse(max_msg_size=1024, compress=False)
        await ws.prepare(request)
        while not ws.closed:
            packet = await asyncio.wait_for(stream.readexactly(3840), timeout=4)
            received = time.monotonic_ns()
            await asyncio.wait_for(ws.send_bytes(packet), timeout=.4)
            send_ns = time.monotonic_ns() - received
            gap = received - previous if previous else 0
            sent += 1
            if startup is not None and sent <= 250:
                startup.append((received, received + send_ns))
            if gap >= 40_000_000 or send_ns >= 20_000_000:
                stalls.append(dict(packet=sent, ns=received, gap_us=gap//1000, send_us=send_ns//1000))
            previous = received
    except (ConnectionError, asyncio.IncompleteReadError, TimeoutError):
        pass
    finally:
        writer.close()
        # Bound diagnostics and keep disk I/O off the packet path.
        with contextlib.suppress(OSError):
            with (current[2] / "data" / f"sound-{started}.json").open("xb") as out:
                extra = {"startup_read_send_end_ns": startup} if startup is not None else {}
                out.write(session.encode(dict(start_ns=started, sent=sent, stalls=list(stalls), **extra)))
    return ws


def frame(packet):
    head, image = packet.split(b"\n", 1)
    item = json.loads(head)
    require(item["screen"] in evidence.SCREENS and item["width"] in (1280, 1920) and item["height"] == 720,
            "Unexpected LIVI window")
    require(len(image) == item["bytes"] and hashlib.sha256(image).hexdigest() == item["jpeg_sha256"],
            "Changed packet")
    return item


def video_buffer(row):
    if (os.getenv("A3_VIDEO_SERIAL_MAIN") == "1" and row.get("wayland_video") and row.get("record")
            and not row.get("a1_run") and not row.get("road_run")):
        return deque(maxlen=4)
    return None


def latest_frame(folder, screen, last, ordered):
    path = folder / (screen + ".frame")
    identity = path.stat()
    previous = last.get(screen, ())
    if previous[:2] == (identity.st_mtime_ns, identity.st_ino):
        return None
    with path.open("rb") as src:
        identity = os.fstat(src.fileno())
        packet = src.read(4 << 20)
    item = frame(packet)
    require(item["screen"] == screen, "Incorrect channel")
    if ordered and previous and item["seq"] <= previous[2]:
        last[screen] = (identity.st_mtime_ns, identity.st_ino, previous[2])
        return None
    last[screen] = (identity.st_mtime_ns, identity.st_ino, item["seq"])
    return item, packet


def next_display(folder, screen, last, inflight, video):
    busy = sum(s == screen for s, _ in inflight)
    if screen != "main" or video is None:
        return latest_frame(folder, screen, last, False) if busy < 2 else None
    # Keep polling the live slot during a slow canvas ACK. Never evict a queued packet.
    if len(video) < video.maxlen:
        current = latest_frame(folder, screen, last, True)
        if current is not None:
            video.append(current)
    return video.popleft() if video and not busy else None


async def displays(request):
    current = live_session()
    if not current:
        raise web.HTTPConflict()
    row, folder, archive = current
    ws = web.WebSocketResponse(max_msg_size=1024, heartbeat=12, compress=False)
    await ws.prepare(request)
    start = time.monotonic_ns()
    name = f"browser-{start}.jsonl"
    inflight, last = {}, {}
    video = video_buffer(row)
    peak = 0
    samples = {s: deque(maxlen=400) for s in evidence.SCREENS}
    with (archive / "data" / name).open("xb", buffering=0) as out:
        def log(kind, **fields):
            out.write(session.encode(dict(event=kind, ns=time.monotonic_ns(), **fields)))

        async def receive():
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                key = data["screen"], data["seq"]
                ticket = inflight.pop(key)
                now = time.monotonic_ns()
                if data["state"] == "draw":
                    elapsed = (now-ticket["sample_ns"])/1e6
                    samples[key[0]].append((now, elapsed))
                    if "marker" in data and ticket.get("video_id") is not None:
                        word = data["marker"]
                        require(word is None or type(word) is int and 0 <= word < 2**32, "Invalid marker")
                        ticket["canvas_word"] = word
                    log("draw_ack", **ticket, host_elapsed_ms=elapsed)
                elif data["state"] == "discard":
                    log("discard", **ticket)
                else:
                    break

        log("open", run=row["run"], **({"main_fifo": video.maxlen} if video is not None else {}))
        reader = asyncio.create_task(receive())
        try:
            plane_id = plane_source(row)
            await ws.send_json(dict(type="session", run=row["run"], log=name, width=row["width"],
                                    a1=plane_id[0] if plane_id else None, paired_road=bool(row.get("road_run")),
                                    independent_driver=bool(row.get("road_manual"))))
            health = last_state = 0
            while not reader.done() and not ws.closed:
                now = time.monotonic_ns()
                if now >= health:
                    status = session.file_json(folder / "windows.json")
                    if now - status["ns"] >= 2_000_000_000 or not (folder / "control.sock").is_socket():
                        break
                    summary = {}
                    for screen, history in samples.items():
                        recent = [ms for when, ms in history if now-when < 3_000_000_000]
                        summary[screen] = dict(changes=len(recent)/min(3, (now-start)/1e9),
                                               elapsed=evidence.stats(recent))
                    await ws.send_json(dict(type="metrics", metrics=summary, limit=status.get("recording_limit", [])))
                    if (folder / "media.json").exists():
                        await ws.send_json(dict(type="media", media=session.file_json(folder / "media.json")))
                    health = now + 500_000_000
                vehicle = folder / "vehicle.json"
                if (stamp := vehicle.stat().st_mtime_ns) != last_state:
                    last_state = stamp
                    latest = (await asyncio.to_thread(session.vehicle_state, row, folder)
                              if row.get("road_manual") else session.vehicle_state(row, folder))
                    await ws.send_json(dict(type="state", state=latest))
                for screen in evidence.SCREENS:
                    ready = next_display(folder, screen, last, inflight, video)
                    if video is not None and screen == "main":
                        peak = max(peak, len(video))
                    if ready is None:
                        continue
                    item, packet = ready
                    item["send_ns"] = time.monotonic_ns()
                    inflight[screen, item["seq"]] = item
                    await asyncio.wait_for(ws.send_bytes(packet), timeout=1)
                await asyncio.sleep(.005)
        except (ConnectionError, OSError, TimeoutError):
            pass
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, ValueError, KeyError, TypeError, ConnectionError):
                await reader
            extra = dict(main_queued=len(video), main_peak=peak) if video is not None else {}
            log("close", pending=len(inflight), **extra)
    return ws


def application(port, display=None):
    require(3000 <= port <= 65535, "Invalid port")
    app = web.Application(client_max_size=4096, middlewares=[access(port)])
    app.on_response_prepare.append(headers)
    for url in FILES:
        app.router.add_get(url, asset)
    app.router.add_get("/status", info)
    app.router.add_get("/recordings", recordings)
    if display is not None:
        app[WINDOW] = display
        app.router.add_get("/g04", display.show)
    app.router.add_get("/route.json", route_json)
    app.router.add_get("/sound", sound)
    app.router.add_get("/stream", displays)
    app.router.add_get("/plane", plane)
    app.router.add_post("/control", command)
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=3862)
    args = parser.parse_args()
    web.run_app(application(args.port), host="127.0.0.1", port=args.port, access_log=None, shutdown_timeout=2)


if __name__ == "__main__":
    main()
