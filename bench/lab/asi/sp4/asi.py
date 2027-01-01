#!/usr/bin/env python3
"""Local presentation adapter for the simulated a3-phone-link/1 phone.

The P3853 service and guest do not gain a device. In an isolated test session
the host can provide the HMI with four content resources. LabPhone is a lab
label outside the Java technology enum. It names no projection platform.
All other reads stay with the guest. The adapter has no licensing, pairing,
authorization or activation functionality.
"""
import argparse
import asyncio
from contextlib import suppress
from functools import lru_cache
import io
import json
import math
from pathlib import Path
import signal
import sys
import time

import aiohttp
from aiohttp import web
from PIL import Image, ImageDraw
from websockets.asyncio.client import unix_connect
from websockets.asyncio.server import unix_serve
from websockets.exceptions import ConnectionClosed, WebSocketException

from bench import LINUX, LIVE, atomic
from asi_cell import offline_cell
from phone import link
from phone.journey import Journey

SERVICE = "/smartphoneintegration"
SOCKET, PICTURE = LINUX / "asi.sock", LINUX / "asi-central.jpg"
COVERS = "/images/asi/"                                  # lab/screen.py serves them. The page capture allows /images
TECHNOLOGY = "LabPhone"
NAME = "Telefono di prova"
DEVICE = "1ab0f03e-5a4e-5d0c-8a51-5b0f3c1e0a01"          # Ours. The other identifiers are those of the original service
IDS = {"trackData": "157ea653-c6d9-542c-87a3-66eb39e143ca", "player": "0426e76d-4a1f-5b06-ae7a-40f4922148fc",
       "callState": "1ab0f03e-5a4e-5d0c-8a51-5b0f3c1e0a02"}
CONTENT = ("devices", "trackData", "player", "callState")
BUTTONS = {"skip_forward": "next", "skip_backward": "previous"}
CALLS = {"accept_or_hold": "answer", "end_and_accept": "answer", "end_or_decline": "hangup", "end_all": "hangup"}
KEYS = {"skip_forward_pressed": "next", "skip_backward_pressed": "previous", "phone_accept_pressed": "answer",
        "phone_reject_pressed": "hangup"}
REGION, SCALE = (128, 66, 1412, 654), 654 / 720          # Layer of the original page for a phone, in central pixels
ENTERTAINMENT, GROUP = "/entertainmentcontrol", "SMARTPHONEINTEGRATION"


def now_us():
    return time.monotonic_ns() // 1000


@lru_cache
def cover(index, size=360):
    """The picture that lab/phone/ui/screens.js draws from the track number, as PNG for the viewer."""
    back, one, two = (("#17414f", "#ffa54a", "#f3f1ea"), ("#5b2f2a", "#f0d9a8", "#e2513f"),
                      ("#20443a", "#d8e06b", "#f3f1ea"), ("#33384f", "#9fd2e4", "#ffa54a"))[index % 4]
    image = Image.new("RGB", (size, size), back)
    draw = ImageDraw.Draw(image)
    x, y, r = size * (.35 + .1 * (index % 4)), size * .4, size * .22
    draw.ellipse((x - r, y - r, x + r, y + r), fill=one)
    for k in range(6):
        points = [(size * i / 24, size * (.58 + k * .075 + .025 * math.sin(i * (.5 + index * .13) + k))) for i in range(25)]
        draw.line(points, fill=two, width=round(size * .022), joint="curve")
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


class Refused(Exception):
    pass


class Provider:
    def __init__(self, args):
        self.args, self.phone, self.process = args, None, None
        self.meta = {}
        self.empty = {key: self.data(key) for key in CONTENT}
        self.watchers, self.sent = {}, dict(self.empty)
        self.picture_seq = 0
        self.log = args.log.open("a", buffering=1)
        self.stopped = asyncio.Event()

    def note(self, event, **fields):
        self.log.write(json.dumps(dict(host_us=now_us(), event=event, **fields), ensure_ascii=False) + "\n")

    # What the HMI reads

    def item(self, resource, key, name, **fields):
        return dict(id=key, name=name, uri=f"rudi:{SERVICE}$/{resource}/{key}", **fields)

    def data(self, resource, origin=""):
        active, track = bool(self.meta), self.meta.get("track") or {}
        call = self.meta.get("call") or {"state": "idle"}
        about = {}
        if active:
            about = dict(title=track["title"], artist=track["artist"], album=track["album"],
                         coverURL=f"{origin}{COVERS}{track['index']}.png", duration=round(track["duration_s"]),
                         timePosition=int(track["position_s"]))
        if resource == "devices":
            return [self.item(resource, DEVICE, NAME, deviceName=NAME, attached=True,
                              activeTechnology=TECHNOLOGY, supportedTechnology=[])] if active else []
        if resource == "trackData":
            return [self.item(resource, IDS["trackData"], about.get("title", "no track"), **about)]
        if resource == "player":
            if not active:
                return [self.item(resource, IDS["player"], "smartphoneintegration/player", supportedButtonTypes=[])]
            return [self.item(resource, IDS["player"], "smartphoneintegration/player", track=about,
                              supportedButtonTypes=["play", "pause", "play_pause", *BUTTONS],
                              playback=dict(status="playing" if track["playing"] else "paused", playbackApp=NAME,
                                            repeatMode="off", shuffleMode="off"))]
        if resource == "callState":
            if not active or call["state"] == "idle":
                return []
            state = "ringing" if call["state"] == "ringing" else "active"
            return [self.item(resource, IDS["callState"], call["name"], callDirection="incoming", callState=state,
                              callerName=call["name"], uniqueCallID="1", duration=int(call["seconds"]) if state == "active" else 0)]
        return []

    # What the HMI asks for

    async def act(self, name, origin):
        if name in ("play", "pause", "play_pause"):
            playing = self.meta.get("track", {}).get("playing")
            if (name == "play") == bool(playing) and name != "play_pause":
                return
            name = "play"                                # The phone knows one toggle
        self.note("command", name=name, origin=origin)
        await self.tell(dict(type="act", name=name))

    async def change(self, resource, key, command, body):
        if not self.meta:
            raise Refused("Phone unavailable")
        if resource == "player" and command == "update" and key in ("", IDS["player"]):
            button = body["buttonEvent"]
            name = BUTTONS.get(button["type"], button["type"])
            if name not in ("play", "pause", "play_pause", *BUTTONS.values()):
                raise Refused("Unsupported button")
            if button["state"] == "pressed":
                await self.act(name, "local player")
        elif resource == "callState" and command == "update" and key in ("", IDS["callState"]):
            await self.act(CALLS[body["action"]], "local callState")
        elif resource == "touchEvents" and command == "insert":
            if body["state"] == "pressed":
                x, y = body["currentX"], body["currentY"]
                if not (0 <= x < REGION[2] and 0 <= y < REGION[3]):
                    raise Refused("Touch outside the phone")
                self.note("touch", x=x, y=y)
                await self.tell(dict(type="touch", x=x / SCALE, y=y / SCALE))
        elif resource == "hardkeyEvents" and command == "insert":
            await self.act(KEYS[body.get("event") or body["name"]], "hardkeyEvents")
        else:
            raise Refused("Unsupported command")
        await self.refresh()

    async def command(self, hmi, message):
        resource, _, key = message["path"].strip("/").partition("/")
        command, body = message.get("command"), message.get("body") or {}
        self.note("local.control", resource=resource, command=command)
        reply = dict(headers={"$request-command": command, "$request-path": message["path"]},
                     service=SERVICE, requestId=message["requestId"], type="actionResponse", body=None,
                     statusCode=201 if command == "insert" else 200)
        try:
            await self.change(resource, key, command, body)
        except (Refused, KeyError, TypeError):
            reply.update(type="actionError", statusCode=400)
        await hmi.send(json.dumps(reply))
        await hmi.send(json.dumps(dict(service=SERVICE, requestId=message["requestId"], type="actionCompleted")))

    async def present(self, hmi, resource, query, stock):
        """Keep the live Java envelope. Reuse its empty body on disconnect."""
        if self.meta:
            items = self.data(resource, hmi.request.headers["Origin"])
            wanted = query.get("search")
            if isinstance(wanted, dict):
                items = [i for i in items if all(i.get(k) == v for k, v in wanted.items())]
            body = dict(total=len(items), data=items, totalPages=min(1, len(items)))
            if items:
                body.update(offset=0, offsetId=items[0]["id"])
            stock = dict(stock, body=body)
        await hmi.send(json.dumps(stock))

    async def refresh(self):
        changed = set()
        for resource in CONTENT:
            data = self.data(resource)
            if data != self.sent.get(resource):
                self.sent[resource] = data
                changed.add(resource)
        for (hmi, _), (resource, query, stock) in list(self.watchers.items()):
            if resource in changed:
                with suppress(ConnectionClosed):
                    await self.present(hmi, resource, query, stock)
        if changed:
            self.note("sent", resources=sorted(changed), pages=len({h for h, _ in self.watchers}))

    @staticmethod
    def local_control(message):
        path = message.get("path", "").strip("/")
        resource, _, key = path.partition("/")
        if message.get("command") == "update" and resource in ("player", "callState") and key == IDS[resource]:
            field = "buttonEvent" if resource == "player" else "action"
            return set(message.get("body") or {}) == {field}
        return message.get("command") == "insert" and path in ("touchEvents", "hardkeyEvents")

    async def relay(self, hmi):
        """Always forward reads. Only subscribe after a successful, empty Java response."""
        pending = {}
        try:
            async with unix_connect(str(LIVE / "r.sock"), uri="ws://localhost:14713/", compression=None,
                                    max_size=8 << 20, origin=hmi.request.headers["Origin"]) as original:
                async def down():
                    async for raw in original:
                        msg = json.loads(raw) if isinstance(raw, str) and f'"{SERVICE}"' in raw else {}
                        rid = msg.get("requestId")
                        if msg.get("service") == SERVICE and rid in pending:
                            resource, query = pending[rid]
                            self.watchers.pop((hmi, rid), None)
                            valid = (msg.get("type") == "actionResponse" and msg.get("statusCode") == 200
                                     and (msg.get("headers") or {}).get("$request-path") == "/" + resource
                                     and (msg.get("body") or {}).get("data") == self.empty[resource])
                            self.note("stock.reply", resource=resource, id=rid, status=msg.get("statusCode"),
                                      empty=valid, subscribed=bool(query.get("autosubscribe")))
                            if not valid or not query.get("autosubscribe"):
                                del pending[rid]
                            if valid:
                                if query.get("autosubscribe"):
                                    self.watchers[hmi, rid] = resource, query, msg
                                await self.present(hmi, resource, query, msg)
                                continue
                        await hmi.send(raw)

                back = asyncio.create_task(down())
                back.add_done_callback(lambda _: asyncio.create_task(hmi.close()))
                try:
                    async for raw in hmi:
                        msg = json.loads(raw) if isinstance(raw, str) and f'"{SERVICE}"' in raw else {}
                        if msg.get("service") == SERVICE:
                            rid = msg["requestId"]
                            pending.pop(rid, None)
                            self.watchers.pop((hmi, rid), None)
                            if msg.get("type") == "actionRequest":
                                path = msg.get("path", "")
                                if msg.get("command") == "retrieve" and path in {"/" + name for name in CONTENT}:
                                    pending[rid] = path[1:], msg.get("body") or {}
                                elif self.local_control(msg):
                                    await self.command(hmi, msg)
                                    continue
                        await original.send(raw)
                finally:
                    back.cancel()
                    with suppress(asyncio.CancelledError):
                        await back
        except (OSError, WebSocketException) as error:
            self.note("relay.closed", reason=type(error).__name__)
            await hmi.close(1011)
        finally:
            for item in [w for w in self.watchers if w[0] is hmi]:
                del self.watchers[item]

    # Source manager

    async def select(self):
        """Ask the original source manager for the smartphone group, as a person does in the source list."""
        while not self.stopped.is_set():
            await asyncio.sleep(1)
            if not self.meta:
                continue
            try:
                async with unix_connect(str(LIVE / "r.sock"), uri="ws://localhost:14713/", compression=None, max_size=8 << 20,
                                        origin="http://127.0.0.1:3857") as original:
                    async def ask(number, path, command="retrieve", body=None):
                        await original.send(json.dumps(dict(type="actionRequest", service=ENTERTAINMENT, requestId=number,
                                                            command=command, path=path, body=body or {}, headers=None)))
                        while (reply := json.loads(await original.recv())).get("requestId") != number:
                            pass
                        return reply
                    async with asyncio.timeout(60):
                        group = next(g for g in (await ask(1, "/groups"))["body"]["data"] if g.get("type") == GROUP)
                        target = next(t for t in (await ask(2, "/targets"))["body"]["data"] if t.get("type") == "MAIN")
                        reply = await ask(3, "/targets/" + target["id"], "update", dict(activeGroup=group["uri"]))
                self.note("source", group=GROUP, status=reply.get("statusCode"))
                return
            except (OSError, WebSocketException, TimeoutError, StopIteration, KeyError, TypeError) as error:
                self.note("source.retry", reason=type(error).__name__)

    # The phone

    async def tell(self, message):
        if self.phone and not self.phone.closed:
            await self.phone.send_json(message)

    async def link(self, request):
        if request.headers.get("Origin") != f"http://127.0.0.1:{self.args.port}" or self.phone is not None:
            raise web.HTTPForbidden
        socket = web.WebSocketResponse(max_msg_size=8 << 20, heartbeat=20, compress=False)
        await socket.prepare(request)
        self.phone = socket
        self.picture_seq = 0
        try:
            async for message in socket:
                if message.type == aiohttp.WSMsgType.BINARY:
                    head, _ = link.parse(message.data)
                    if head["display"] == link.CENTRAL and head["format"] == link.JPEG:
                        atomic(PICTURE, message.data)
                        self.picture_seq = head["seq"]
                elif message.type == aiohttp.WSMsgType.TEXT:
                    await self.phone_text(json.loads(message.data))
        finally:
            if self.phone is socket:
                self.phone, self.meta = None, {}
                PICTURE.unlink(missing_ok=True)
                self.note("phone.closed")
                await self.refresh()
        return socket

    async def phone_text(self, message):
        if message.get("type") == "hello" and message.get("protocol") == "a3-phone-link/1":
            packages = {(p := link.package(text))["name"]: p for text in message["packages"][:8]}
            self.note("phone.linked", protocol=message["protocol"])
            await self.tell(dict(type="car", cluster_area=[691, 206, 539, 384], cluster_window=[560, 120, 800, 480],
                                 content="map", night=True, layout=next(iter(packages)), packages=packages))
        elif message.get("type") == "meta":
            before, self.meta = self.meta, {k: message[k] for k in ("seq", "turn", "track", "call")}
            old, new = (((m.get("track") or {}).get("index"), (m.get("track") or {}).get("playing"),
                         (m.get("call") or {}).get("state")) for m in (before, self.meta))
            if old != new:
                self.note("phone.changed", seq=message["seq"], track=new[0], title=self.meta["track"]["title"], playing=new[1], call=new[2])
            await self.refresh()

    async def drive(self):
        """Vehicle samples pace the phone. It draws one set of pictures for each sample."""
        journey, seq, last = Journey(), 0, time.monotonic()
        journey.running = self.args.drive
        while not self.stopped.is_set():
            await asyncio.sleep(1 / self.args.rate)
            now, seq = time.monotonic(), seq + 1
            journey.advance(min(.5, now - last))
            last = now
            with suppress(ConnectionError):
                await self.tell(dict(type="vehicle", source="SIMULATED", seq=seq, host_us=time.time_ns() // 1000,
                                     running=journey.running, **journey.state()))

    async def control(self, request):
        """Fingers on the phone itself, and the state for a test."""
        if request.method == "POST":
            if request.headers.get("X-A3-Lab") != "phone":
                raise web.HTTPForbidden
            name = request.match_info["name"]
            if name not in ("play", "next", "previous", "call", "answer", "hangup"):
                raise web.HTTPNotFound
            self.note("finger", name=name)
            await self.tell(dict(type="act", name=name))
        meta = dict(self.meta, pages=len({h for h, _ in self.watchers}), picture=self.picture_seq)
        return web.json_response(meta)

    async def run(self):
        if SOCKET.exists():
            raise FileExistsError(SOCKET)
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, self.stopped.set)
        here = Path(link.__file__).parent
        app = web.Application()
        app.add_routes([web.get("/link", self.link), web.get("/state", self.control), web.post("/act/{name}", self.control),
                        web.get("/route.json", lambda _: web.FileResponse(here / "route.json")),
                        web.static("/ui", here / "ui"), web.static("/packages", here / "packages")])
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.args.port).start()
        jobs = [asyncio.create_task(self.drive())] + ([asyncio.create_task(self.select())] if self.args.select else [])
        try:
            async with unix_serve(self.relay, str(SOCKET), compression=None, max_size=8 << 20):
                if self.args.phone:
                    self.process = await asyncio.create_subprocess_exec(
                        sys.executable, "-B", str(here / "phone.py"), f"http://127.0.0.1:{self.args.port}/ui/phone.html")
                print(f"ASI http://127.0.0.1:{self.args.port}/state", flush=True)
                await self.stopped.wait()
        finally:
            SOCKET.unlink(missing_ok=True)
            PICTURE.unlink(missing_ok=True)
            if self.process and self.process.returncode is None:
                self.process.terminate()
                await self.process.wait()
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            await runner.cleanup()
            self.log.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    parser.add_argument("--port", type=int, default=3863)
    parser.add_argument("--phone", action="store_true", help="Start the synthetic phone of lab/phone too")
    parser.add_argument("--no-select", dest="select", action="store_false", help="Leave the active audio source alone")
    parser.add_argument("--no-drive", dest="drive", action="store_false", help="Keep the car of the phone map still")
    parser.add_argument("--rate", type=float, default=10, help="Vehicle samples and phone pictures per second")
    parser.add_argument("--log", type=Path, default=LINUX / "asi.jsonl")
    args = parser.parse_args()
    if not (3000 <= args.port <= 65535 and 0 < args.rate <= 30):
        parser.error("Choose a local port >= 3000 and 0 < rate <= 30")
    offline_cell()
    asyncio.run(Provider(args).run())


if __name__ == "__main__":
    main()
