#!/usr/bin/env python3
"""Pair a private P3853 restore and SW0088 over the bench UART; only the phone is simulated.

Use lab/cell room arm, lab/cell room x86, then lab/cell exec ASI01 with a fresh L-number.
The lab/start recorder owns all guest inputs and A1 data. This driver uses only
the existing menu, vehicle and phone controls. It never writes a CSI or A1 pixel.
"""
import argparse
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time

import aiohttp
from PIL import Image
import psutil

import asi
from asi_cell import offline_cell
from asi_frames import PLAYER, SIZE, cover_pixels, digest, read, require
from asi_proof import PHONE, QA, SNAP, Trial, child, stock, wait
from bench import LINUX, LIVE, ROOT, RUNS, save, sha256
import browser
import drive

OPTIONS = """--objective full --clock-divisor 2 --ipu-clock --observer full --app-trace
--manager-trace --confirm-plane --gpu-experiment simd-use --scan-store tmpfs --scan-poll-ms 2
--italian --clock --settings-ms 1000 --a1-compression 1""".split()
ACTIVE = LINUX / "active.json"


def latest(path):
    try:
        return read(path)
    except FileNotFoundError:
        return {}


def photo(directory, label, stem):
    path = LIVE / stem
    header = latest(path.with_suffix(".json"))
    if not header:
        return
    filename = "current.bgrx" if stem == "current" else "cluster-video.bgrx"
    try:
        raw = (LIVE / filename).read_bytes()
    except FileNotFoundError:
        return
    checksum = "sha256" if stem == "current" else "video_sha256"
    if (header != latest(path.with_suffix(".json")) or digest(raw) != header.get(checksum)
            or len(raw) != 4 * SIZE[0] * SIZE[1]):
        return
    if stem == "current" and (header["category"], header["plane"]) != ("HYBRID", "A1"):
        return
    image = Image.frombytes("RGB", SIZE, raw, "raw", "BGRX")
    image.save(directory / f"{label}-{stem}.png", compress_level=1)
    return dict(header=header, covers=[cover_pixels(image, i) for i in range(2)])


class FpkTrace(Trial):
    """Collect receiver evidence without controlling the original page."""

    def __init__(self, run):
        super().__init__(QA / run, None, None)
        self.last = None
        self.module_hashes, self.module_errors = {}, []

    async def response(self, response):
        # Chromium can evict the scripts from its inspector cache during the video stream.
        super().response(response)
        path = "/" + response.url.rsplit("/", 1)[-1]
        if self.resources.get(path) is not response:
            return
        try:
            require(response.status == 200, "Failed HMI script request")
            self.module_hashes[path] = digest(await response.body())
            save(self.out / "hmi-modules.json", self.module_hashes)
        except Exception as exc:
            self.module_errors.append(dict(path=path, error=str(exc)[:180]))

    async def sample(self, page, state):
        self.page = page
        if state["screen"] != "Screen:" + PLAYER:
            return
        dom = await self.dom()
        if dom != self.last:
            self.event("dom", **dom)
            self.last = dom

    async def finish(self, instance):
        save(self.out / "receiver.json", dict(instance=instance, wire=self.wire, events=self.events,
                                               http=self.counters, module_errors=self.module_errors))


class Sequence:
    def __init__(self, run, out, http, stream, covers_only):
        self.run, self.out, self.http, self.stream = run, out, http, stream
        self.covers_only = covers_only
        self.owner = self.root = self.instance = self.last = None
        self.phase, self.counter, self.cycle = "start", 0, 0
        self.next_at, self.ack_at, self.since = 0, None, None
        self.hold("start", 0)

    def note(self, event, **fields):
        record = dict(host_us=asi.now_us(), event=event, **fields)
        self.stream.write(json.dumps(record, separators=(",", ":")) + "\n")
        if event != "sample":
            print(event, json.dumps(fields, ensure_ascii=False)[:240], flush=True)

    def hold(self, phase, seconds):
        self.phase = phase
        self.since = time.monotonic()
        self.next_at = self.since + seconds
        self.ack_at = None
        self.note("phase", name=phase, seconds=seconds)

    async def handset(self, name=None):
        opts = dict(headers={"X-A3-Lab": "phone"})
        request = self.http.post(PHONE + "/act/" + name, **opts) if name else self.http.get(PHONE + "/state")
        async with request as response:
            require(response.status == 200, "Phone unavailable")
            row = await response.json()
        if name:
            self.note("gesture", name=name, before=row["track"])
        return row

    async def prepare(self):
        async with asyncio.timeout(35):
            while not asi.SOCKET.is_socket() or not (await self.handset()).get("track"):
                await asyncio.sleep(.2)
            await self.handset("play")
            while (await self.handset())["track"]["playing"]:
                await asyncio.sleep(.2)
        state = await self.handset()
        require(state["track"]["index"] == 0, "Unexpected initial phone track")
        save(self.out / "phone-start.json", state)

    def sample(self):
        owner = latest(ACTIVE)
        if not owner:
            return
        require(owner["run"] == self.run, "Another session is active")
        root = Path(owner["root"])
        if not (LIVE / "r.sock").is_symlink():
            return
        current = latest(root.parent / "browser.json")
        if not current.get("available") or not current.get("running"):
            return
        if not self.owner:
            self.root, self.owner, self.instance = root, owner, current["instance"]
        require(self.owner == owner and current["instance"] == self.instance, "Session changed")
        row = latest(root / "fpk.json")
        if not row:
            return
        j, p = (row[side].get("display") or {} for side in ("J285", "P3853"))
        frame = latest(LIVE / "current.json")
        source = latest(LIVE / "cluster.json")
        state = (j, p, current.get("screen"), source.get("video_screen"), current.get("active"))
        if state != self.last:
            self.note("display", j285=j, p3853=p, screen=state[2], video=state[3], active=state[4])
            self.last = state
        self.note("sample", phase=self.phase, fpk=row, a1_frame=frame.get("frame"), a1_sha=frame.get("sha256"),
                  csi_frame=source.get("frame"), video_sha=source.get("video_sha256"))
        if (row["ready"] and all(row[x]["ack"] and row[x]["sync"] for x in ("J285", "P3853"))
                and j.get("state") == p.get("state") == 3 and not current["menu_waiting"]
                and 0 <= asi.now_us() - current["observed_us"] < 2_500_000
                and 0 <= asi.now_us() - row["host_us"] < 2_500_000):
            return j, p, state[3]

    async def record(self):
        self.counter += 1
        label = f"{self.counter:02d}-{self.phase}"
        captures = {}
        for name in ("current", "cluster"):
            for attempt in range(5):
                captures[name] = photo(self.out, label, name)
                if captures[name] or name == "cluster" and self.phase in ("start", "bc", "end"):
                    break
                await asyncio.sleep(.03)
        info = dict(host_us=asi.now_us(), phone=await self.handset(), fpk=latest(self.root / "fpk.json"),
                    browser=latest(self.root.parent / "browser.json"), **captures)
        save(self.out / (label + ".json"), info)
        self.note("sample_live", name=label, covers=(captures.get("current") or {}).get("covers"),
                  track=info["phone"]["track"]["title"])

    def menu(self, name):
        with browser.controls():
            browser.select(self.owner, self.instance, name)
        self.note("menu", name=name, request=read(self.root / "context.json"))

    def view(self):
        state = drive.request()
        require(not state.get("pending") and not state["speed_kmh"] and not state["tach_rpm"],
                "VIEW requires an idle vehicle")
        seq = drive.request(dict(instance=state["instance"], seq=state["seq"],
                                 speed_kmh=0, tach_rpm=0, key="view"))
        self.note("view", seq=seq, instance=state["instance"])

    def release(self):
        state = drive.request()
        require(state.get("key") == "view" and not state.get("pending"), "Missing VIEW acknowledgement")
        seq = drive.request(dict(instance=state["instance"], seq=state["seq"], speed_kmh=0, tach_rpm=0))
        self.note("neutral", seq=seq, instance=state["instance"])

    def dwell(self, condition, seconds=17):
        if not condition:
            self.ack_at = None
            return False
        if self.ack_at is None:
            self.ack_at = time.monotonic()
            self.note("acknowledged", name=self.phase, dwell=seconds)
        return time.monotonic() - self.ack_at >= seconds

    async def tick(self):
        sample = self.sample()
        if not sample:
            return
        j, p, screen = sample
        now = time.monotonic()
        bc = j["context"] in (176, 177) and p["context"] == 176
        audio = j["context"] == p["context"] == 32 and j["focus"] == p["focus"] == 8 and screen == PLAYER
        if self.phase == "start" and self.dwell(bc):
            await self.record()
            self.menu("BC")
            self.hold("bc", 0)
        elif self.phase == "bc" and self.dwell(bc):
            await self.record()
            self.menu("Audio")
            self.hold("audio", 0)
        elif self.phase == "audio":
            if self.dwell(audio):
                await self.record()
                save(self.out / "guest-during.json", await asyncio.to_thread(stock))
                if p["view"] != 2:
                    self.view()
                    self.hold("compact", 0)
                else:
                    self.hold("first", 0)
            elif now - self.since > 38 and self.cycle < 2:
                self.cycle += 1
                await self.record()
                self.menu("BC")
                self.hold("bc", 0)
        elif self.phase == "compact" and self.dwell(audio):
            self.release()
            await self.record()
            self.hold("first", 0)
        elif self.phase == "first" and self.dwell(audio, 17):
            await self.record()
            await self.handset("next")
            self.hold("second", 17)
        elif self.phase == "second" and audio and now >= self.next_at:
            await self.record()
            if self.covers_only:
                self.menu("BC")
                self.hold("end", 0)
            else:
                await self.handset("play")
                self.hold("playing", 7)
        elif self.phase == "playing" and audio and now >= self.next_at:
            await self.record()
            await self.handset("play")
            self.hold("paused", 12)
        elif self.phase == "paused" and audio and now >= self.next_at:
            await self.record()
            await self.handset("previous")
            self.hold("return", 17)
        elif self.phase == "return" and audio and now >= self.next_at:
            await self.record()
            await self.handset("play")
            self.hold("first-playing", 8)
        elif self.phase == "first-playing" and audio and now >= self.next_at:
            await self.record()
            await self.handset("play")
            self.hold("first-paused", 15)
        elif self.phase == "first-paused" and audio and now >= self.next_at:
            await self.record()
            self.menu("BC")
            self.hold("end", 0)
        elif self.phase == "end" and self.dwell(bc):
            await self.record()
            self.hold("complete", 0)


@asynccontextmanager
async def launcher(out, run, boot, duration):
    command = [str(ROOT / "lab/start"), run, "--attach", boot, "--duration", str(duration), *OPTIONS]
    save(out / "launcher.json", command)
    with (out / "launcher.log").open("xb") as log:
        proc = await asyncio.create_subprocess_exec(*command, stdout=log, stderr=log,
                                                  env=dict(os.environ, A3_ASI="1", A3_ASI_TRACE="1"))
        try:
            yield proc
        finally:
            if proc.returncode is None:
                proc.terminate()
            await proc.wait()


def footprint():
    processes = psutil.Process().children(recursive=True)
    listeners = sorted({c.laddr.ip for c in psutil.net_connections("tcp") if c.status == psutil.CONN_LISTEN})
    require(all(ip == "127.0.0.1" for ip in listeners), "Only local listeners are allowed")
    rss, guests = 0, []
    for proc in processes:
        with suppress(psutil.NoSuchProcess):
            rss += proc.memory_info().rss
            if proc.name().startswith("qemu-system-"):
                guests.append(Path(proc.exe()).name)
    require(rss < 10 << 30 and len(guests) == len(set(guests)) <= 3, "Paired bench limit exceeded")
    return dict(host_us=asi.now_us(), listeners=listeners, rss_bytes=rss, guests=sorted(guests))


async def observe(sequence, proc, duration):
    deadline = time.monotonic() + duration + 285
    resources = []
    error = None
    while proc.returncode is None:
        if not resources or asi.now_us() - resources[-1]["host_us"] >= 5_000_000:
            resources.append(footprint())
            save(sequence.out / "resources.json", resources)
        if error is None:
            try:
                await sequence.tick()
            except Exception as exc:
                error = repr(exc)
                sequence.note("sequence_failure", error=error)
        require(time.monotonic() < deadline, "Launcher time limit")
        await asyncio.sleep(.5)
    sequence.note("launcher_exit", status=proc.returncode, phase=sequence.phase, error=error)
    return dict(status=proc.returncode, phase=sequence.phase, error=error)


async def run(name, duration, covers_only):
    offline_cell()
    require(re.fullmatch(r"L9[0-9]{2}", name), "Use a private L9xx")
    require({n for _, n in socket.if_nameindex()} == {"lo"}, "The cell must be offline")
    boot = "A" + name[1:]
    out, arm = QA / name, LINUX / "p" / boot
    require(all(not p.exists() for p in (out, arm, RUNS/name, ACTIVE, asi.SOCKET, LINUX/f"{name}.start.jsonl"))
            and not (LIVE / "r.sock").is_symlink(), "Use a fresh boot and run in an idle cell")
    require(all(read(p)["phase"] == "closed" for p in (LINUX / "p").glob("A*/status.json")), "An ARM guest is open")
    out.mkdir(mode=0o700)
    save(out / "variant.json", dict(run=name, boot=boot, duration_s=duration, lab_stage=False, covers_only=covers_only,
                                     phone="SIMULATED", keyboard="SIMULATED", video="HYBRID"))
    for sig in (signal.SIGTERM, signal.SIGHUP):
        asyncio.get_running_loop().add_signal_handler(sig, asyncio.current_task().cancel)
    with (out / "snapshot.log").open("xb") as stream:
        subprocess.run(["sha256sum", "--check", "--strict", "SHA256SUMS"], cwd=SNAP / "S02",
                       stdout=stream, check=True)
    save(out / "sources.json", {f: sha256(ROOT/f) for f in ("lab/asi_cluster.py", "lab/asi_proof.py",
        "lab/asi.py", "lab/asi_frames.py", "lab/screen.py", "lab/browser.py", "lab/start", "lab/run.py",
        "lab/transport.py", "lab/phone/ui/phone.js", "source/tools/mmi_j285_video.js")})
    async with child(out / "supervisor.log", SNAP / "tool/arm.py", boot, "--restore", SNAP / "S02",
                     "--icount", "--lifetime", str(duration + 480), TMPDIR="/dev/shm") as supervisor:
        def ready():
            require(supervisor.returncode is None, "ARM restore failed")
            return latest(arm / "status.json").get("ready")
        await wait("P3853 ready", ready, 150)
        save(out / "guest-before.json", await asyncio.to_thread(stock, True))
        async with (child(out / "provider.log", "lab/asi.py", "--phone", "--no-select", "--no-drive", "--rate", "3",
                          "--log", out / "provider.jsonl", TMPDIR="/dev/shm"),
                    aiohttp.ClientSession(trust_env=False) as http):
            with (out / "sequence.jsonl").open("x", buffering=1) as stream:
                scenario = Sequence(name, out, http, stream, covers_only)
                await scenario.prepare()
                async with launcher(out, name, boot, duration) as proc:
                    result = await observe(scenario, proc, duration)
        save(out / "guest-after.json", await asyncio.to_thread(stock))
    require(read(arm / "status.json")["phase"] == "closed", "P3853 still running")
    save(out / "closed.json", dict(run=name, boot=boot, closed=True, **result))
    require(result["phase"] == "complete" and not result["error"] and result["status"] == 0,
            "Sequence incomplete; check recorded frames")
    print("Sequence complete. Audit the recording before attributing A1 pixels.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    parser.add_argument("--duration", type=int, default=440, choices=range(240, 901), metavar="SECONDS")
    parser.add_argument("--covers-only", action="store_true", help="Hold both tracks paused, then return to BC")
    args = parser.parse_args()
    os.umask(0o077)
    asyncio.run(run(args.run, args.duration, args.covers_only))
