#!/usr/bin/env python3
"""Exercise the stock P3853 audio screen with local, fictional phone content.

Run in an offline ASI cell with a fresh A-number. --verify reads an existing run without a VM.
The only guest is an isolated read-only S02 restore. The UART display peer,
phone and the content adapter are simulations. No SW0088 machine is started.
"""
import argparse
import asyncio
from collections import Counter
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

import aiohttp
from playwright.async_api import async_playwright
import psutil
from websockets.asyncio.client import unix_connect

import asi
from asi_cell import offline_cell
from asi_frames import (EMPTY, PLAYER, cover_pixels, digest, live_frame, playback,
                        read, require, save_frame, stable_no_device, verify_frames)
from asi_peer import DisplayPeer
from bench import LINUX, ROOT, rudi, save, sha256
import browser
from mmi_web import index_files
from phone import link
import transport

SNAP = ROOT.parent / "audi-a3-cells/_shared/mmi-snapshot"
QA = LINUX / "qa/phase2/SP4-GPT"
PHONE = "http://127.0.0.1:3863"
SCENES = {"00-empty": (2, None), "01-marea": (2, 0), "02-marea-paused": (2, 0),
          "03-marea-small": (1, 0), "04-tetti-small": (1, 1), "05-tetti": (2, 1),
          "05a-ringing": (1, 1), "05b-active": (2, 1), "06-tetti-playing": (2, 1), "07-empty": (2, None)}
CALL_SAMPLES = {"05a-ringing": ("ringing", "04-tetti-small"), "05b-active": ("active", "05-tetti")}


def stock(select=False):
    """Probe the guest directly over the private forwarding port, outside the content adapter."""
    with rudi(timeout=25) as ask:
        def get(service, name):
            code, reply = ask(service, "/" + name)
            require(code == 200 and isinstance(reply.get("data"), list), f"Missing {service}/{name}")
            return reply["data"]

        target = next(x for x in get(asi.ENTERTAINMENT, "targets") if x["type"] == "MAIN")
        group = next(x for x in get(asi.ENTERTAINMENT, "groups") if x["type"] == asi.GROUP)
        sources = group["activeSource"]
        row = dict(host_us=asi.now_us(), active=target["activeGroup"]["id"], group=group["id"],
                   type=sources["type"], source=sources["sourceState"])
        for resource in asi.CONTENT:
            items = get(asi.SERVICE, resource)
            row[resource] = [item["name"] for item in items]
        if select:
            code, _ = ask(asi.ENTERTAINMENT, "/targets/" + target["id"], {"activeGroup": group["uri"]}, "update")
            require(code == 200, "The original source manager refused the ASI group")
            row["select_status"] = code
        return row


async def wait(label, ready, limit=40):
    until = asi.now_us() + limit * 1_000_000
    while asi.now_us() < until:
        if result := ready():
            return result
        await asyncio.sleep(.075)
    raise TimeoutError(label)


@asynccontextmanager
async def child(log, *args, **env):
    with log.open("xb") as stream:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", *args, start_new_session=True, stdout=stream, stderr=stream,
            env=dict(os.environ, PYTHONPATH=str(ROOT / "lab"), **env))
        try:
            yield process
        finally:
            if process.returncode is None:
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 25)
            except TimeoutError:
                os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
                raise
            require(process.returncode == 0, f"{args[0]} exited with {process.returncode}, see {log}")


def footprint():
    processes = psutil.Process().children(recursive=True)
    listeners = sorted({c.laddr.ip for c in psutil.net_connections("tcp") if c.status == psutil.CONN_LISTEN})
    require(listeners == ["127.0.0.1"], f"Unexpected TCP listeners {listeners}")
    guests = [p for p in processes if p.name().startswith("qemu-system-")]
    require(len(guests) == 1 and guests[0].name().startswith("qemu-system-aar"), "Expected one ARM guest")
    rss = sum(p.memory_info().rss for p in processes)
    require(rss < 10 << 30, "Bench process RSS exceeded 10 GiB")
    return dict(listen=listeners, guests=len(guests), rss_bytes=rss)


class Trial:
    def __init__(self, out, peer, http):
        self.out, self.peer, self.http = out, peer, http
        self.wire, self.resources, self.counters = [], {}, Counter()
        self.page_errors, self.warnings, self.events = [], [], []
        self.console_errors = Counter()
        self.after = 0

    def event(self, label, **fields):
        self.events.append(dict(label=label, host_us=asi.now_us(), **fields))

    def observe(self, raw):
        if not isinstance(raw, str) or asi.SERVICE not in raw:
            return
        msg = json.loads(raw)
        path = (msg.get("headers") or {}).get("$request-path")
        if msg.get("service") != asi.SERVICE or msg.get("type") != "actionResponse" or path not in (
                "/devices", "/trackData", "/callState"):
            return
        items = msg["body"]["data"]
        data = [{k: item[k] for k in ("name", "activeTechnology", "title", "album", "artist", "coverURL",
                                     "duration", "timePosition", "callState", "callerName") if k in item}
                for item in items]
        self.wire.append(dict(host_us=asi.now_us(), path=path, id=msg["requestId"], status=msg["statusCode"], data=data))

    def response(self, response):
        path = urlsplit(response.url).path
        if path.startswith(("/asi-fpk-fpk-", "/fpk-fpk-module-", "/main.")) and path.endswith(".js"):
            self.resources[path] = response
        if path in ("/x86/annotations", "/x86/video") or path.startswith(asi.COVERS):
            size = response.headers.get("x-fpk-bytes", "-")
            self.counters[f"{path} {response.status} {size}"] += 1

    async def open(self, runtime):
        self.chrome = await runtime.chromium.launch(headless=True, args=[
            "--disable-background-networking", "--disable-component-update", "--disable-sync",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
            "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows"])
        self.context = await self.chrome.new_context(viewport=dict(width=1920, height=1080), service_workers="block",
                                                     locale="it-IT", timezone_id="Europe/Rome")
        await self.context.route("**/*", browser.route_local)
        self.page = page = await self.context.new_page()
        page.on("websocket", lambda ws: ws.on("framereceived", self.observe))
        page.on("pageerror", lambda exc: self.page_errors.append(str(exc)[:180]))
        async def console(message):
            if message.type == "warning" and message.text.startswith("BrowserFpk"):
                self.warnings.append(dict(host_us=asi.now_us(), text=message.text[:180], dom=await self.dom()))
            elif message.type == "error":
                path = urlsplit(message.location["url"]).path[:100]
                self.console_errors[path] += 1
                self.event("console.error", path=path, text=message.text[:180])
        page.on("console", console)
        page.on("response", self.response)
        await page.goto(browser.ORIGIN + browser.PAGE, wait_until="domcontentloaded")
        await page.wait_for_function("() => !document.querySelector('#contexts').hidden", timeout=60000)
        await wait("P3853 initial synchronization", lambda: self.peer.sync_seen and self.peer.status[0] == 3, 60)

    async def set_view(self, view):
        first = len(self.peer.events)
        self.after = asi.now_us()
        tid = self.peer.audio(view)
        def answered():
            expected = bytes((0x20, view << 4 | 8))
            return (self.peer.status[:3] == b"\x03" + expected and self.peer.sync_seen and
                    any(raw[:3] == b"\x04" + expected and raw[-1] >> 4 == tid >> 4
                        for event in self.peer.events[first:] if event["name"] == "P3853.message"
                        for raw in [bytes.fromhex(event["data"])]))
        await wait(f"No original Audio response for view {view}", answered)
        self.event("audio", view=view, tid=tid)

    async def state(self):
        if self.http is None:
            return {}
        async with self.http.get(PHONE + "/state") as reply:
            return await reply.json()

    async def dom(self):
        return await self.page.evaluate("""() => {
            const screen = document.querySelector('#driver')?.contentDocument?.querySelector('au3-fpk-screen')
            const art = screen?.querySelector('img[src*="/images/asi/"]')
            return {screen:screen?.id, text:screen?.textContent?.trim() || '', cover:art?.src, width:art?.naturalWidth,
                    images:[...(screen?.querySelectorAll('img[src]') || [])].map(i=>i.getAttribute('src').slice(0,100))}
        }""")

    async def capture(self, name):
        view, index = SCENES[name]
        screen = EMPTY if index is None else PLAYER
        async with asyncio.timeout(35):
            while True:
                await asyncio.sleep(.09)
                sample = live_frame(view, screen, self.after)
                if not sample:
                    continue
                dom, phone = await self.dom(), await self.state()
                media = phone.get("track")
                if dom.get("screen") != "Screen:" + screen:
                    continue
                if index is not None:
                    if not media or media["index"] != index or media["title"] not in dom["text"]:
                        continue
                    if not playback(sample[3], view, media):
                        continue
                    if view == 2:
                        back, sun = cover_pixels(sample[3], index)
                        if (back < 30000 or sun < 6000 or dom.get("width") != 360 or
                                dom.get("cover") != browser.ORIGIN + asi.COVERS + f"{index}.png"):
                            continue
                elif media or not stable_no_device(sample[3]):
                    continue
                save_frame(self.out, name, sample, dom, phone)
                self.event("frame", name=name, since_us=self.after, video_us=sample[0]["cluster"]["video_host_us"])
                return sample[0]["cluster"]

    async def action(self, name):
        """Generate a gesture on the local phone or a local test-client control, never a steering-wheel event."""
        self.after = asi.now_us()
        self.event("action", name=name)
        if name == "call":
            async with self.http.post(PHONE + "/act/call", headers={"X-A3-Lab": "phone"}) as response:
                require(response.status == 200, "Synthetic ring failed")
            return
        is_call = name in ("answer", "hangup")
        resource = "callState" if is_call else "player"
        body = (dict(action={"answer": "accept_or_hold", "hangup": "end_all"}[name]) if is_call
                else dict(buttonEvent=dict(type=name, state="pressed")))
        async with unix_connect(str(asi.SOCKET), uri="ws://localhost:14713/", origin=browser.ORIGIN,
                                compression=None) as conn, asyncio.timeout(10):
            # A control can only address the synthetic receiver in this isolated host socket.
            await conn.send(json.dumps(dict(type="actionRequest", service=asi.SERVICE, requestId=1,
                                            path=f"/{resource}/{asi.IDS[resource]}", command="update", body=body)))
            ack = json.loads(await conn.recv())
            require(ack.get("statusCode") == 200 and ack["requestId"] == 1, f"Local action {name} failed")

    async def phone_state(self, index, playing, call="idle", *, save_picture=None):
        async with asyncio.timeout(6):
            while True:
                await asyncio.sleep(.04)
                state = await self.state()
                track = state.get("track") or {}
                if (track.get("index"), track.get("playing"), (state.get("call") or {}).get("state")) != (index, playing, call):
                    continue
                if save_picture:
                    if state["seq"] != state["picture"] or not asi.PICTURE.exists():
                        continue
                    header, body = link.parse(asi.PICTURE.read_bytes())
                    if header["seq"] != state["seq"] or state["seq"] != state["picture"]:
                        continue
                    (self.out / f"{save_picture}.jpg").write_bytes(body)
                    save(self.out / f"{save_picture}.json", dict(source="SIMULATED", frame=header, phone=state,
                                                               dom=await self.dom(), sha256=digest(body)))
                return state

    async def run(self):
        await self.set_view(2)
        await self.capture("00-empty")
        if self.http is None:
            self.event("resources", **footprint())
            require(not asi.SOCKET.exists(), "Adapter present during control")
            return
        phone = await self.context.new_page()
        await phone.route("**/*", lambda route: route.continue_()
                          if route.request.url.startswith(PHONE + "/") else route.abort())
        self.after = asi.now_us()
        phone.on("pageerror", lambda exc: self.page_errors.append(str(exc)[:180]))
        await phone.goto(PHONE + "/ui/phone.html")
        await self.phone_state(0, True, save_picture="phone-map")
        first = await self.capture("01-marea")
        self.event("resources", **footprint())
        position = int((await self.state())["track"]["position_s"])
        await wait("Track clock", lambda: any(x.get("timePosition", 0) > position for e in self.wire
                                               if e["path"] == "/trackData" for x in e["data"]))
        await self.action("pause")
        paused = await self.phone_state(0, False)
        await asyncio.sleep(1.3)
        again = await self.phone_state(0, False)
        self.event("pause", first=paused["track"]["position_s"], last=again["track"]["position_s"],
                   ticks=again["seq"] - paused["seq"])
        # A pause can hold the last frame. Require a later acquisition than the initial title.
        self.after = first["video_host_us"] + 1
        await self.capture("02-marea-paused")
        await self.set_view(1)
        await self.capture("03-marea-small")
        await self.action("skip_forward")
        await self.phone_state(1, False)
        await self.capture("04-tetti-small")
        await self.set_view(2)
        await self.capture("05-tetti")
        for command, state, name in (("call", "ringing", "05a-ringing"), ("answer", "active", "05b-active"),
                                     ("hangup", "idle", None)):
            await self.action(command)
            await wait("Live call state on the HMI connection", lambda: any(
                e["host_us"] >= self.after and e["path"] == "/callState"
                and (e["data"] or [{}])[0].get("callState", "idle") == state for e in self.wire), 4)
            if name:
                # A switch of layout forces a new video capture after the call message.
                await self.set_view(SCENES[name][0])
                await self.capture(name)
            if state == "active":
                save(self.out / "guest-during.json", await asyncio.to_thread(stock))
            await self.phone_state(1, False, state, save_picture="phone-" + state)
        await self.action("play")
        title = (await self.phone_state(1, True))["track"]["title"]
        await wait("Second track clock", lambda: any(x.get("title") == title and x["timePosition"] >= 2
                                                    for e in self.wire if e["path"] == "/trackData" for x in e["data"]))
        await self.capture("06-tetti-playing")
        self.after = asi.now_us()
        self.event("disconnect")
        await phone.close()
        await self.capture("07-empty")

    async def modules(self):
        # Compare the executed modules byte-for-byte against the read-only HMI ramdisk.
        modules = {}
        with (LINUX / "assets/display.cpio").open("rb") as stream:
            files = index_files(stream)
            for path, response in self.resources.items():
                offset, size = files[path]
                raw = await response.body()
                require(response.status == 200 and raw == os.pread(stream.fileno(), size, offset), "Modified HMI module")
                modules[path] = digest(raw)
        save(self.out / "hmi-modules.json", modules)

    async def finish(self):
        if hasattr(self, "page") and not self.page.is_closed():
            save(self.out / "kombi.json", await self.page.evaluate("fetch('/x86/kombi').then(r=>r.json())"))
            save(self.out / "last-dom.json", await self.dom())
        save(self.out / "browser.json", dict(wire=self.wire, http=self.counters, events=self.events,
                                             warnings=self.warnings, page_errors=self.page_errors,
                                             console_errors=self.console_errors))
        if hasattr(self, "chrome"):
            await self.chrome.close()


async def exercise(out, root, control):
    peer = DisplayPeer(root, out)
    adapter = nullcontext() if control else child(
        out / "provider.log", "lab/asi.py", "--no-select", "--no-drive", "--rate", "5",
        "--log", out / "provider.jsonl")
    with tempfile.TemporaryDirectory(dir=LINUX, prefix="sp4-") as work:
        async with (transport.endpoints(Path(work)), peer.attached(), adapter,
                    child(out / "viewer.log", "lab/screen.py", "--fpk-video", A3_ASI="0" if control else "1"),
                    aiohttp.ClientSession(trust_env=False) as http, async_playwright() as runtime):
            try:
                await wait("Viewer and provider", lambda: (control or asi.SOCKET.is_socket())
                           and "http://localhost:3857" in (out / "viewer.log").read_text())
                trial = Trial(out, peer, None if control else http)
                try:
                    await trial.open(runtime)
                    await trial.run()
                    save(out / "guest-after.json", await asyncio.to_thread(stock))
                    await trial.modules()
                finally:
                    await trial.finish()
            finally:
                save(out / "display-peer.json", peer.events)


async def run(boot, out, control):
    require({name for _, name in socket.if_nameindex()} == {"lo"}, "The cell must be offline")
    root = LINUX / "p" / boot
    require(not root.exists() and not asi.SOCKET.exists(), "Use a fresh boot id in an idle cell")
    out.mkdir(mode=0o700, parents=True)
    os.environ["TMPDIR"] = "/dev/shm"
    for sig in (signal.SIGTERM, signal.SIGHUP):
        asyncio.get_running_loop().add_signal_handler(sig, asyncio.current_task().cancel)
    with (out / "snapshot.log").open("xb") as log:
        subprocess.run(["sha256sum", "--check", "--strict", "SHA256SUMS"], cwd=SNAP / "S02", stdout=log, check=True)
    async with child(out / "supervisor.log", SNAP / "tool/arm.py", boot, "--restore", SNAP / "S02",
                     "--icount", "--lifetime", "480") as process:
        def ready():
            require(process.returncode is None, "ARM restore failed")
            path = root / "status.json"
            return path.is_file() and read(path)["ready"]
        await wait("P3853 ready", ready, 125)
        save(out / "guest-ready.json", read(root / "status.json"))
        save(out / "guest-before.json", await asyncio.to_thread(stock, True))
        await exercise(out, root, control)
    require(read(root / "status.json")["phase"] == "closed", "P3853 not closed")
    for name in ("boot.json", "status.json", "resources.json"):
        save(out / name, read(root / name))
    save(out / "run.json", dict(utc=datetime.now(timezone.utc).isoformat(), boot=boot, cell=os.environ["A3_CELL"],
                                closed=True, clock="host CLOCK_MONOTONIC µs", snapshot="S02", control=control,
                                call_frames=not control,
                                sources={f: sha256(ROOT / f) for f in ("lab/asi.py", "lab/asi_peer.py", "lab/screen.py",
                                         "lab/asi_proof.py", "lab/asi_frames.py", "lab/phone/ui/phone.js",
                                         "lab/phone/kombi.py", "source/tools/mmi_j285_video.js")}))


def verify(out):
    require(read(out / "status.json")["phase"] == "closed", "Guest left running")
    boot = read(out / "boot.json")
    require("share=off,readonly=on" in str(boot["command"]) and "restrict=on" in str(boot["command"])
            and boot["runtime"] == "original" and boot["command"][boot["command"].index("-m") + 1] == "5632",
            "Wrong ARM session")
    modules = read(out / "hmi-modules.json")
    require(all(any(name.startswith(prefix) for name in modules)
                for prefix in ("/main.", "/fpk-fpk-module-", "/asi-fpk-fpk-")), "Missing HMI script")
    with (LINUX / "assets/display.cpio").open("rb") as stream:
        files = index_files(stream)
        for path, checksum in modules.items():
            offset, size = files[path]
            require(digest(os.pread(stream.fileno(), size, offset)) == checksum, "Stock script digest differs")
    run = read(out / "run.json")
    control = run.get("control", False)
    call_frames = run.get("call_frames", False)
    phases = ("before", "after") if control else ("before", "during", "after")
    direct = [read(out / f"guest-{phase}.json") for phase in phases]
    require(direct[0]["select_status"] == 200 and all(row["group"] == row["active"] for row in direct[1:]),
            "Original group selection missing")
    require(all(row["devices"] == row["callState"] == [] and row["trackData"] == ["no track"]
                and row["type"] == "SPI" and row["source"] == "EMPTY" for row in direct), "Unexpected stock device")
    record = read(out / "browser.json")
    wire, events = record["wire"], record["events"]
    require(not record["page_errors"], f"Browser errors: {record['page_errors']}")
    resources = next(e for e in events if e["label"] == "resources")
    require(resources["listen"] == ["127.0.0.1"] and resources["guests"] == 1
            and resources["rss_bytes"] < 10 << 30, "Resource or isolation check failed")
    require(direct[0]["host_us"] < resources["host_us"] < direct[1]["host_us"] and
            (control or direct[1]["host_us"] < direct[2]["host_us"]), "Guest samples out of order")
    traces = read(out / "kombi.json")["events"]
    views = {e["viewsize"] for e in traces if e.get("command") == "insert" and e.get("context") == 32
             and e.get("path") == "/mmidisplaystatuses" and e.get("focus") == 2 and any(
                 t.get("statusCode") == 201 and t["connection"] == e["connection"] and t["requestId"] == e["requestId"]
                 and t["path"] == e["path"] and t["host_us"] > e["host_us"] for t in traces)}
    if control:
        require(2 in views and not (out / "provider.jsonl").exists() and
                {e["path"] for e in wire} == {"/devices", "/callState"} and
                all(e["status"] == 200 and e["data"] == [] for e in wire), "Unexpected stock ASI response")
        return dict(boot=boot["boot"], source="P3853 without adapter", peer="SIMULATED", j285_a1=False,
                    stock_source="EMPTY", status_views=sorted(views), console_errors=record["console_errors"],
                    verified_frames=verify_frames(out, {"00-empty": SCENES["00-empty"]}))
    calls = [(e["data"] or [{}])[0].get("callState", "idle") for e in wire if e["path"] == "/callState"]
    calls = [state for i, state in enumerate(calls) if i == 0 or state != calls[i-1]]
    require(calls == ["idle", "ringing", "active", "idle"], "Missing HMI call-state changes")
    devices = [e["data"] for e in wire if e["path"] == "/devices"]
    require(not devices[0] and not devices[-1] and any(x.get("activeTechnology") == asi.TECHNOLOGY
            for d in devices for x in d), "Incomplete device lifecycle")
    require(views == {1, 2}, "Missing KombiSync confirmations")
    pause = next(e for e in events if e["label"] == "pause")
    require(pause["ticks"] >= 2 and pause["first"] == pause["last"], "Unstable playback pause")
    for name in ("map", "ringing", "active", "idle"):
        meta = read(out / f"phone-{name}.json")
        require(meta["frame"]["seq"] == meta["phone"]["seq"] and meta["sha256"] == sha256(out / f"phone-{name}.jpg")
                and meta["phone"]["call"]["state"] == ("idle" if name == "map" else name), "Unpaired phone picture")
    provider = [json.loads(line) for line in (out / "provider.jsonl").read_text().splitlines()]
    require({e["resource"] for e in provider if e["event"] == "stock.reply" and e["empty"] and e["subscribed"]}
            >= {"devices", "trackData", "callState"}, "Original ASI reads missing")
    for reply in wire:
        require(reply["status"] == 200 and any(e["event"] == "stock.reply" and e["empty"] and e["subscribed"]
                and e["id"] == reply["id"] and e["resource"] == reply["path"][1:]
                and e["host_us"] < reply["host_us"] for e in provider), "Unbound ASI reply")
    require([e["name"] for e in provider if e["event"] == "command"] == ["play", "next", "answer", "hangup", "play"],
            "Missing local phone command")
    sequence = [2, 1, 2, 1, 2] if call_frames else [2, 1, 2]
    require([e["view"] for e in events if e["label"] == "audio"] == sequence, "View sequence")
    for e in (e for e in events if e["label"] == "audio"):
        raw = bytes((4, 32, e["view"] << 4 | 8))
        require(any(r["name"] == "P3853.message" and bytes.fromhex(r["data"])[:3] == raw
                    and bytes.fromhex(r["data"])[-1] >> 4 == e["tid"] >> 4 and r["us"] <= e["host_us"]
                    for r in read(out / "display-peer.json")), "Unanswered serial request")
    frames = verify_frames(out, {k: v for k, v in SCENES.items() if call_frames or k not in CALL_SAMPLES})
    if call_frames:
        for name, (state, reference) in CALL_SAMPLES.items():
            stamp = frames[name]["video_us"]
            doc = read(out / (name + ".json"))
            call = doc["phone"]["call"]
            latest = [e for e in wire if e["path"] == "/callState" and e["host_us"] <= stamp][-1]
            require(call["state"] == state and latest["data"][0]["callState"] == state
                    and latest["data"][0]["callerName"] == call["name"], f"{name}: mismatched call state")
            previous = read(out / (reference + ".json"))["cluster"]
            frames[name].update(call=state, same_as_before=previous["video_sha256"] == doc["cluster"]["video_sha256"])
        end = next(e["host_us"] for e in events if e.get("name") == "hangup" and e["label"] == "action")
        require(frames["05b-active"]["video_us"] < direct[1]["host_us"] < end, "Expected direct read during active call")
    require(frames["02-marea-paused"]["progress_px"] > frames["01-marea"]["progress_px"]
            and frames["05-tetti"]["progress_px"] == 0 < frames["06-tetti-playing"]["progress_px"],
            "Expected both progress bars to advance")
    require(read(out / "00-empty.json")["cluster"]["video_sha256"] == read(out / "07-empty.json")["cluster"]["video_sha256"],
            "Disconnect did not restore the no-device raster")
    first = next(e for e in provider if e["event"] == "phone.changed" and e["track"] == 1)
    elapsed = (frames["04-tetti-small"]["video_us"] - first["host_us"]) / 1000
    require(elapsed > 0, "Inconsistent change timestamps")
    result = dict(boot=boot["boot"], source="HYBRID", vm="P3853", peer="SIMULATED", j285_a1=False,
                  verified_frames=frames, call_states=calls, status_views=sorted(views), stock_source="EMPTY",
                  second_title_sample_ms=round(elapsed, 2), peak_guest_rss_kib=read(out / "resources.json")["peak_rss_kib"],
                  viewer_http=record["http"], viewer_warnings=record["warnings"],
                  console_errors=record["console_errors"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("boot")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true", help="Check saved evidence without booting P3853")
    mode.add_argument("--control", action="store_true", help="Run the same guest and viewer with no adapter or phone")
    args = parser.parse_args()
    require(re.fullmatch(r"A[0-9]{3,5}", args.boot), "Expected an Axxx boot identifier")
    os.umask(0o077)
    out = QA / args.boot
    if args.verify:
        subprocess.run(["sha256sum", "--check", "--strict", "--quiet", "SHA256SUMS"], cwd=out, check=True)
        result = verify(out)
        require(result == read(out / "result.json"), "Result differs from the original measurement")
    else:
        offline_cell()
        asyncio.run(run(args.boot, out, args.control))
        result = verify(out)
        save(out / "result.json", result)
        files = sorted(p for p in out.iterdir() if p.is_file())
        (out / "SHA256SUMS").write_text("".join(f"{sha256(p)}  {p.name}\n" for p in files))
    print(json.dumps(result, indent=2))
    print("PASS: BrowserFpk and SW0088 annotation reader only. A1 not tested.", flush=True)


if __name__ == "__main__":
    main()
