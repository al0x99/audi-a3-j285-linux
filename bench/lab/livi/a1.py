"""Run a stationary LIVI to GNAV experiment and keep raw evidence separate from verdicts."""
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess as sp
import sys
import tempfile
import time
import zlib

import numpy as np

from lab import closed_run
from lab.nav.export import export
from . import a1_movie, evidence, session, verify_frames, view_park
from .build import HERE, LAB, PROJECT, digest, locked, require, verify_payload
from .verify_frames import get, sha

CELLS = PROJECT.parent / "audi-a3-cells"
ARCHIVE = Path(os.environ.get("BENCH_STORAGE", "/mnt/bench")) / "audi-a3/livi3"
CELL = PROJECT / "lab/cell"
BASE = "d92f65377f3202fa5dd16eb8e8836f8806712c2780395890fe3a188e9cdbd01c"
VIEW_PLAN = dict(contract=view_park.CONTRACT, command=view_park.VIEW, count=1, retries=0,
                 roi_xywh=list(verify_frames.CLASSIC), park=view_park.PARK,
                 map_xywh=[712, 212, 496, 59], cutoff_us=72_000_000, window_us=25_000_000,
                 markers=3, span_us=1_000_000, max_gap_us=2_500_000, readback_us=15_000_000)


def save(path, row):
    with path.open("xb") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(session.encode(row))


def now_us():
    return time.monotonic_ns() // 1000


def view_geometry(image):
    from lab import wheel_geometry
    # L9891/L9805: the GNAV strip above the marker survives both the tile and VIEW.
    band = sha(image[verify_frames.crop(VIEW_PLAN["map_xywh"])] & 0xffffff)
    center = sha(image[verify_frames.crop(verify_frames.CLASSIC)] & 0xffffff)
    # Exclude map ink touching the Classic arcs on a measurement copy only.
    sides = image.copy()
    sides[:, 679:1241] = 0
    rims = wheel_geometry.rims(sides)
    gap = int(rims[1][1] - rims[0][1] - (rims[0][0] + rims[1][0]) / 2) if rims else None
    profile = "classic" if rims == wheel_geometry.CLASSIC else None
    if rims == [(310, 321, 507), (310, 1599, 507)]:
        profile = "compact"
    return dict(marker=verify_frames.marker(image), gap=gap, rims=rims, profile=profile,
                map_band=band == "6c2f6bb6be9cf77650f602fd80217f7d4ac57199921927c3ebf96bdf6615a4d2",
                bare_map=center == "00367b4b7a5716b5acfa17bdb68a915e38df5320c8fde911f96e45bd47eb7de1")


def steady(history, shot):
    if not (shot["map_band"] and shot["marker"] and shot["profile"] == "classic" and not shot["bare_map"]):
        history.clear()
        return False
    if history:
        last = history[-1]
        if (not 0 < shot["monotonic_us"] - last["monotonic_us"] <= VIEW_PLAN["max_gap_us"]
                or shot["frame"] <= last["frame"] or shot["marker"] < last["marker"]):
            history.clear()
        elif shot["marker"] == last["marker"]:
            return False
    history.append(shot)
    return (len(history) >= VIEW_PLAN["markers"]
            and shot["monotonic_us"] - history[0]["monotonic_us"] >= VIEW_PLAN["span_us"])


def gpu_stamps(lines, wanted):
    """Match each captured frame to its own checkpoint and verified presentation."""
    from lab import scanout, timebase

    proofs = {}
    stamps: dict[int, tuple[int, int] | None] = {}
    last = order = None
    for line in lines:
        if not line.startswith((b"APL proof ", b"APL present ", b"APL scan ticks=")):
            continue
        row = scanout._fields(line)
        if line.startswith(b"APL scan "):
            tick = timebase.number(row, b"ticks")
            frame = tick + timebase.number(row, b"missed")
            if frame not in wanted:
                continue
            require(frame not in stamps, "Duplicate VIEW scan")
            stamps[frame] = None
            if last:
                latch, at_tick, at_frame, us, crc = last
                if (latch == timebase.number(row, b"latches") and at_tick <= tick and at_frame <= frame
                        and row[b"pending"] == row[b"resets"] == row[b"errors"] == b"0"):
                    stamps[frame] = us, crc
            continue

        key = timebase.number(row, b"tick"), timebase.number(row, b"frame")
        if line.startswith(b"APL proof "):
            require(key not in proofs, "Duplicate VIEW GPU proof")
            proofs[key] = row
            continue
        current = (timebase.number(row, b"latch"), *key, timebase.number(row, b"us"))
        require(order is None or all(a < b for a, b in zip(order, current)), "Unordered VIEW presentation")
        order, last = current, None
        proof = proofs.get(key)
        if not timebase.number(row, b"different") or proof is None:
            continue
        try:
            scanout._check(row, proof, None)
        except (ValueError, KeyError):
            continue  # The unverified presentation displaced the previous latch.
        last = (*current, int(proof[b"scan"], 16))
    return stamps


def fresh_baseline(history, log, checksums, receipts=None):
    """Veto stale Classic candidates before HOLD. Never substitute a later latch."""
    from lab import scanout

    # One bounded snapshot only when steady() would otherwise commit. The device
    # appends to this log. Neither the plane nor the producer is polled here.
    info = view_park.private(log)
    start = max(0, info.st_size - scanout.TAIL_BYTES)
    with os.fdopen(os.open(log, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        require(os.path.samestat(info, os.fstat(stream.fileno())), "VIEW GPU log replaced")
        data = os.pread(stream.fileno(), info.st_size - start, start)
    after = view_park.private(log)
    require(os.path.samestat(info, after) and after.st_size >= info.st_size
            and len(data) == info.st_size - start, "Incomplete VIEW GPU log")

    lines = data.split(b"\n")[1 if start else 0:-1]
    stamps = gpu_stamps(lines, {shot["frame"] for shot in history})
    offered = {}
    if receipts is not None:
        # A fresh GPU presentation can still show a packet submitted before a stall.
        info = view_park.private(receipts)
        require(info.st_size <= 1 << 20, "Excessive VIEW receipts")
        with os.fdopen(os.open(receipts, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            require(os.path.samestat(info, os.fstat(stream.fileno())), "VIEW receipts replaced")
            lines = stream.read(info.st_size).split(b"\n")[:-1]
        for line in lines:
            marker, source_ns, sent_us = json.loads(line)
            require(marker not in offered and 0 <= sent_us * 1000 - source_ns <= verify_frames.MAX_FEED_NS,
                    "Invalid VIEW receipt")
            offered[marker] = source_ns // 1000
    # A missing checkpoint or a clipped proof cannot seed a new sequence. Keep
    # only a contiguous suffix and reapply the exact same marker and span rules.
    kept: list[dict] = []
    ready = False
    for shot in history:
        point = stamps.get(shot["frame"])
        if (point and 0 < shot["monotonic_us"] - point[0] <= verify_frames.AGE_US
                and (receipts is None or 0 < shot["monotonic_us"] - offered.get(shot["marker"], 0)
                     <= verify_frames.AGE_US)
                and checksums[shot["sha256"]] == point[1]):
            ready = steady(kept, shot)
        else:
            kept.clear()
            ready = False
    history[:] = kept
    return ready


def live_shot(live, seen, *, checksums=None):
    meta = view_park.decode(view_park.read(live / "current.json"))
    require((meta["category"], meta["plane"]) == ("HYBRID", "A1"), "Wrong VIEW plane")
    stamp = meta["monotonic_us"]
    if seen < stamp and 0 <= now_us() - stamp <= 1_000_000:
        raw = view_park.read(live / "current.bgrx", verify_frames.SIZE)
        if len(raw) == verify_frames.SIZE and sha(raw) == meta["sha256"] and get(live / "current.json") == meta:
            if checksums is not None and meta["sha256"] not in checksums:
                checksums[meta["sha256"]] = zlib.crc32(raw)
            image = np.frombuffer(raw, "<u4").reshape(verify_frames.HEIGHT, verify_frames.WIDTH)
            return meta, dict(meta, **view_geometry(image))


def capture_view(process, run, variable, source, trace, compact=None):
    base = run.parents[1]
    live, active = base / "live", base / "active.json"
    link = view_park.binding(**trace["binding"])
    view_park.private(live, directory=True)
    view_park.private(source.parent, directory=True)
    deadline = now_us() + VIEW_PLAN["cutoff_us"]
    while not all(p.is_file() for p in (active, run / "x86.json", run / "run.json")):
        require(process.poll() is None and now_us() < deadline, "Missing VIEW owner")
        time.sleep(.1)
    owner = view_park.decode(view_park.read(active))
    exp, machine = get(run / "experiment.json"), get(run / "x86.json")
    args, private = exp["args"], Path(owner["root"])
    root = run / private.name  # Map the guest path into this new cell, never the host lab.
    view_park.profile(args, get(run / "run.json")["options"], link)
    require(owner["run"] == args["name"] == run.name and owner["utc"] == exp["utc"]
            and owner["profile"] == args["profile"] and args["variable"] == variable
            and private.parent == PROJECT / ".local-mmi/linux/runs" / run.name and private.name.startswith("vm-")
            and root.resolve(strict=True) == root and root.stat().st_uid == os.geteuid()
            and not root.stat().st_mode & 0o077 and live.resolve(strict=True) == live
            and machine["host_us"] <= now_us() and machine["accel"] == args["accel"]
            and exp["code"]["lab/livi_frame.py"] == sha(verify_frames.adapter_bytes(compact))
            and exp["code"]["lab/view_park.py"] == digest(HERE / "view_park.py")
            and link["run"] == run.name and link["cell"] == trace["cell"] and link["nonce"] in variable,
            "Wrong VIEW owner or profile")
    deadline = machine["host_us"] + VIEW_PLAN["cutoff_us"]
    request = live / "vehicle-request.json"
    history: list[dict] = []
    instance, since, seen = None, None, 0
    checksums: dict[str, int] = {}

    def vehicle():
        nonlocal instance, since
        require(process.poll() is None and view_park.decode(view_park.read(active)) == owner and not any(os.path.lexists(p) for p in
                (root / "signals.bin", root / "signals.ack", run / "scenario.json")), "VIEW owner or inputs changed")
        state = view_park.decode(view_park.read(live / "vehicle.json"))
        instance = instance or state["instance"]
        view_park.vehicle(state, instance, now_us())
        witness = view_park.decode(view_park.read(source))
        view_park.park(witness, link, time.monotonic_ns())
        require(since in (None, witness["since_ns"]), "Interrupted Park readback")
        since = witness["since_ns"]
        return state

    def ready(after=False):
        state = vehicle()
        if after:
            require(state["seq"] == 1 and view_park.decode(view_park.read(request)) == trace["request"],
                    "VIEW request changed")
            view_park.check_packet(root)
        else:
            require(state["seq"] == 0 and not any(os.path.lexists(p) for p in
                    (request, root / "vehicle.bin", root / "vehicle.ack")), "Concurrent vehicle input")
        status = next((e for e in reversed(verify_frames.lines(run / "mmi-peer.jsonl")) if e["event"] == "id2"), None)
        fpk = view_park.decode(view_park.read(root / "fpk.json"))
        nav = view_park.decode(view_park.read(live / "navigation.json"))
        context = dict(id2=status, fpk=fpk, vehicle=state, nav={k: nav[k] for k in view_park.NAV}, us=now_us())
        if view_park.display(context, context["us"], compact=after):
            return context

    with (run / "experiment.json").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while now_us() < deadline:
            time.sleep(.08)
            try:
                if not ready():
                    history.clear()
                    continue
                shot = live_shot(live, seen, checksums=checksums)
            except FileNotFoundError:
                history.clear()
                continue
            if not shot:
                continue
            meta, frame = shot
            seen = meta["monotonic_us"]
            if steady(history, frame) and fresh_baseline(history, root / "qemu.log", checksums, run / "view-csi.jsonl"):
                break
        else:
            raise TimeoutError("No stable parked GNAV map with a distinct tile")
        trace.update(baseline=history, context=ready())
        require(trace["context"] and get(live / "current.json") == meta and now_us() - seen <= 1_000_000,
                "VIEW baseline changed")
        pause = dict(binding=link, instance=instance, hold_us=now_us())
        view_park.publish(live / "view-hold.json", pause)
        # Acknowledge the CSI barrier, then wait for a fresh, uncovered GNAV map on A1.
        while now_us() < min(deadline, pause["hold_us"] + 5_000_000):
            time.sleep(.06)
            require(ready(), "GNAV lost during VIEW hold")
            if not (live / "view-held.json").is_file():
                continue
            held = view_park.decode(view_park.read(live / "view-held.json"))
            require(held == dict(pause, held_us=held["held_us"]) and pause["hold_us"] <= held["held_us"] <= now_us(),
                    "Wrong VIEW barrier")
            shot = live_shot(live, held["held_us"])
            if shot and shot[1]["marker"] and shot[1]["marker"] > frame["marker"] and shot[1]["bare_map"] \
                    and shot[1]["map_band"] and shot[1]["profile"] == "classic":
                break
        else:
            raise TimeoutError("No map-only A1 during VIEW hold")
        trace.update(held=held, pause_map=shot[1])
        view_park.spi(root / "qemu.log")
        sent = dict(view_park.VIEW, instance=instance, host_us=now_us())
        require(ready() and get(live / "current.json") == shot[0] and now_us() - sent["host_us"] <= 250_000
                and now_us() < deadline, "VIEW map changed before issue")
        view_park.request(sent, held, now_us())
        view_park.publish(request, sent)
        trace["request"] = sent
        last_map = trace["pause_map"]
        while now_us() - sent["host_us"] < VIEW_PLAN["readback_us"]:
            state = vehicle()
            require(view_park.decode(view_park.read(request)) == sent, "VIEW request changed")
            try:
                shot = live_shot(live, last_map["monotonic_us"])
            except FileNotFoundError:
                shot = None  # The recorder clears A1 during a plane transition.
            if shot:
                require(shot[1]["map_band"] and shot[1]["bare_map"] and shot[1]["marker"]
                        and shot[1]["marker"] >= last_map["marker"], "Lost map-only A1 inside VIEW")
                last_map = shot[1]
            if state["seq"] or "key" in state or "ack_state" in trace:
                require(view_park.VIEW.items() <= state.items() and state["host_us"] >= sent["host_us"], "Wrong VIEW readback")
                if "ack_state" not in trace:
                    trace.update(ack_state=state, ack_seen_us=now_us())
                if (shot and last_map["monotonic_us"] > trace["ack_seen_us"]
                        and last_map["profile"] == "compact" and last_map["gap"] == 968
                        and last_map["frame"] > trace["pause_map"]["frame"]
                        and last_map["marker"] > trace["pause_map"]["marker"]):
                    context = ready(after=True)
                    if not context or min(context["id2"]["host_us"], context["fpk"]["host_us"]) <= trace["ack_seen_us"]:
                        # The next FPK sample may still be pending. Keep the map and never send VIEW twice.
                        continue
                    trace.update(first_after=last_map, after_context=context)
                    trace["release"] = view_park.release(root / "qemu.log", link, held, sent,
                                                        trace["ack_state"], trace["ack_seen_us"])
                    view_park.publish(live / "view-release.json", trace["release"])
                    return
            time.sleep(.05)
        raise TimeoutError("Missing VIEW readback or fresh A1. Do not retry")


def view_frames(run, trace, origin, samples):
    issued = trace["request"]["host_us"]
    index = {s["frame"]: s for s in samples}
    first = trace["first_after"]

    def measure(s):
        image = verify_frames.bitmap(run, s["a1_file"], s["a1_sha256"])
        return dict(frame=s["frame"], sha256=s["a1_sha256"], monotonic_us=origin + s["stamp_us"],
                    source=s.get("source"), latch=s.get("latch"), end_to_end=s["end_to_end"], **view_geometry(image))

    received = index[first["frame"]]
    original = measure(received)
    require(received["chain"] == "full" and received["gnav_full"] and original["source"] == verify_frames.MAP
            and original["bare_map"] and original["map_band"] and original["profile"] == "compact"
            and original["gap"] == 968 and origin + received["sent_us"] > trace["ack_seen_us"]
            and origin + received["latch_us"] > trace["ack_seen_us"]
            and original["sha256"] == first["sha256"] and original["marker"] == first["marker"] > trace["pause_map"]["marker"]
            and original["monotonic_us"] == first["monotonic_us"] > trace["ack_seen_us"],
            "Unconfirmed A1 readback")
    history: list[dict] = []
    for shot in trace["baseline"]:
        s = index[shot["frame"]]
        require(origin + s["published_us"] < issued, "Late baseline publication")
        before = measure(s)
        require(all(shot[k] == before[k] for k in ("marker", "monotonic_us", "sha256", "gap")), "VIEW frame mismatch")
        stable = steady(history, before)
    require(history and stable and len(history) == len(trace["baseline"])
            and 0 <= trace["held"]["hold_us"] - before["monotonic_us"] <= 1_000_000,
            "Unstable archived VIEW baseline")
    native = all(s["source"] == verify_frames.EXTERNAL and s["end_to_end"] for s in history)
    held = index[trace["pause_map"]["frame"]]
    pause = measure(held)
    require(held["chain"] == "full" and held["gnav_full"] and held["source"] == verify_frames.MAP
            and all(pause[k] == trace["pause_map"][k] for k in ("marker", "monotonic_us", "sha256", "gap"))
            and pause["marker"] > before["marker"] and pause["profile"] == "classic"
            and pause["bare_map"] and pause["map_band"]
            and trace["held"]["held_us"] <= origin + held["sent_us"] < origin + held["published_us"] < issued,
            "Unverified GNAV hold")
    for s in samples:
        if pause["monotonic_us"] <= origin + s["stamp_us"] <= trace["release"]["confirmed_us"]:
            shot = measure(s)
            require(s["chain"] == "full" and s["gnav_full"] and shot["source"] == verify_frames.MAP
                    and shot["map_band"] and shot["bare_map"] and shot["marker"] >= pause["marker"],
                    "Unverified A1 during VIEW")
    after, latches = None, set()
    compact = []
    compact_run = longest = 0
    previous_us = None
    stop = issued + VIEW_PLAN["window_us"]
    for s in samples:
        if (s["chain"] == "full" and s["gnav_full"] and s["latch"] not in latches
                and trace["release"]["confirmed_us"] < origin + min(s["latch_us"], s["offer_us"], s["source_us"])
                and origin + s["published_us"] < stop and s["source"] == verify_frames.EXTERNAL and s["end_to_end"]):
            latches.add(s["latch"])
            shot = measure(s)
            visible = shot["map_band"] and shot["profile"] and not shot["bare_map"]
            if visible and not after:
                after = shot
            if visible and shot["profile"] == "compact" and shot["gap"] == 968:
                if after is None or after["profile"] != "compact":
                    after = shot
                compact.append(shot)
                gap = None if previous_us is None else shot["monotonic_us"] - previous_us
                compact_run = compact_run + 1 if gap is not None and 0 < gap <= VIEW_PLAN["max_gap_us"] else 1
                longest = max(longest, compact_run)
            else:
                compact_run = 0
            previous_us = shot["monotonic_us"]
    return dict(native_baseline=native, before=before, after=after,
                native_resumed=bool(native and after), native_compact_latches=len(compact),
                compact_frames=[s["frame"] for s in compact], longest_compact_sample_sequence=longest,
                ok=bool(native and compact))


def closed_frames(folder, log):
    last = json.loads(log.read_bytes().splitlines()[-1])
    require(last["event"] == "stopped" and last["published"] > 0, "Incomplete Cluster capture")
    items = sorted(folder.iterdir())
    require(len(items) == last["published"] and {f.name for f in items} ==
            {f"{i+1}.bin" for i in range(len(items))}, "Unclosed frame archive")
    require(all(stat.S_ISREG(f.lstat().st_mode) for f in items), "Unexpected file in frame archive")
    return items


def archive(folder, target, out):
    items = closed_frames(folder, out / "capture.log")
    partial = target.with_suffix(".partial")
    with partial.open("xb") as stream:
        sp.run(["tar", "-I", "zstd -2 -T3", "-cf", "-", "--", *(f.name for f in items)],
               cwd=folder, stdout=stream, check=True)
    sp.run(["tar", "--zstd", "--compare", "-f", partial], cwd=folder, check=True)
    checksum = f"{digest(partial)}  {target.name}\n"
    require(not target.exists(), "Existing frame archive")
    partial.rename(target)
    with target.with_suffix(".zst.sha256").open("x") as stream:
        stream.write(checksum)
    with (out / "archive.sha256").open("x") as stream:
        stream.write(checksum)
    require(f"{digest(target)}  {target.name}\n" == checksum, "Archive mismatch")
    for item in items:
        item.unlink()
    folder.rmdir()


STABLE_BC = "03 b1 01 14 00 00 0e 00"
INITIAL_BC = "03 b1 01 24 00 00 0e 08"


def menu_path(root, stable=False, age_ms=0):
    """Correlate the single peer selection with archived status, its transaction and fresh ID2."""
    rows = list(evidence.rows(root / "mmi-peer.jsonl"))
    samples = list(evidence.rows(root / "fpk-samples.jsonl"))
    waiting = [r for r in rows if r["event"] == "menu.ready"]
    sent = [r for r in rows if r["event"] == "menu.request"]
    require(len(waiting) == len(sent) == 1, "Expected one BC agreement and one menu request")
    gate, request = waiting[0], sent[0]
    stamp = gate["host_us"]
    ready = gate["sample"]
    messages = [r for r in rows if r["event"] == "id2" and r["host_us"] <= stamp]
    require(messages, "No BC status before request")
    id2 = messages[-1]
    if stable:
        require(id2["value"] == STABLE_BC,
                "Missing settled BC state before selection")
    if age_ms:
        start = next((i + 1 for i in reversed(range(len(messages))) if messages[i]["value"] != INITIAL_BC), 0)
        require(start < len(messages) and stamp - messages[start]["host_us"] >= age_ms * 1000,
                "BC dwell time not met before selection")
    require(request["context"] == 16 and 0 <= request["host_us"] - stamp <= 2_500_000
            and 0 <= stamp - gate["id2_us"] <= 2_500_000
            and gate["id2_us"] <= id2["host_us"] <= stamp
            and id2["value"].startswith("03 b1 01 ") and bytes.fromhex(id2["value"])[6] & 2,
            "No current BC display for menu request")
    previous = [s for s in samples if s["host_us"] <= ready["host_us"]]
    require(previous and previous[-1] == dict(ready, host_us=previous[-1]["host_us"])
            and 0 <= stamp - ready["host_us"] <= 2_500_000 and ready["ready"] is True
            and all(ready[k]["ack"] and ready[k]["sync"] and ready[k]["beats"] >= 3
                    and ready[k]["display"] == dict(state=3, context=ctx, view=v, focus=1)
                    for k, ctx, v in (("J285", 177, 0), ("P3853", 176, 1))),
            "Missing agreement from the two peers")
    answer = [r for r in rows if r["event"] == "cluster.answer" and r["host_us"] > request["host_us"]
              and r["value"] == "04 10 08 00 00 00 00 %02x" % request["transaction"]]
    require(len(answer) == 1, "No unique Navi acceptance")
    ack = answer[0]["host_us"]
    navigations = [r for r in rows if r["event"] == "id2" and r["host_us"] > ack
                   and r["value"].startswith("03 10 08 ") and bytes.fromhex(r["value"])[6] & 2]
    require(navigations, "No Navi ID2 after menu acceptance")
    navi = navigations[0]["host_us"]
    applies = [s for s in samples if s["host_us"] >= navi and s["ready"]
               and all(s[k]["ack"] and s[k]["sync"] and s[k]["display"] ==
                       dict(state=3, context=16, focus=8, view=v) for k, v in (("J285", 0), ("P3853", 1)))]
    require(applies, "Navi display did not converge")
    return dict(transaction=request["transaction"], bc_us=ready["host_us"], request_us=request["host_us"],
                ack_us=ack, display_us=navi, concordant_us=applies[0]["host_us"])


def validate(root, frames, out, write=False, view=False, main_video=False, *, supplemental=False):
    plan = get(out / "plan.json")
    projected = supplemental or plan.get("reproject", False)
    suffix = "-bilinear" if supplemental else ""
    proof_dir = out / ("proof" + suffix)
    compact = verify_frames.compact_profile(plan.get("view_once", {}))
    summary, sent, samples = verify_frames.verify(root, None, frames, out / "capture.log",
                                                  compact or "classic",
                                                  view_out=out if view else None, reproject=projected)
    if write:
        verify_frames.write_report(proof_dir, summary, sent, samples)
        if not supplemental:
            pubs = session.file_json(root / "published.json")
            matches = [s["frame"] for s in samples if s.get("end_to_end")]
            keep = [matches[(len(matches)-1)*i//4] for i in range(5)] if matches else []
            export(root, out, pubs[0]["frame"], pubs[-1]["frame"], keep)
    else:
        require(json.loads(session.encode(summary)) == session.file_json(proof_dir / "summary.json"),
                "Summary mismatch")
        for key, items in (("offers", sent), ("samples", samples)):
            require(list(evidence.rows(proof_dir / (key + ".jsonl"))) == json.loads(session.encode(items)),
                    f"{key} mismatch")
        sp.run(["sha256sum", "--quiet", "-c", "SHA256SUMS"], cwd=proof_dir, check=True)
    extra = {}
    if projected:
        extra["reprojection"] = summary["reprojection"]["comparisons"]
    if main_video:
        extra["main_video"] = a1_movie.verify(root, out, sent, samples, write, origin_us=summary["origin_us"])
    if view:
        trace = get(out / "view.json")
        extra["view"] = dict(summary["view"], **view_frames(root, trace, summary["origin_us"], samples))
        path = out / ("view-proof" + suffix + ".json")
        if write:
            save(path, extra["view"])
        else:
            require(get(path) == json.loads(session.encode(extra["view"])), "VIEW replay mismatch")
    external = summary.get("external") or {}
    if plan.get("navi_ready") and external.get("correspondence_verified"):
        extra["menu"] = menu_path(root, plan.get("bc_stable", False), plan.get("bc_age_ms", 0))
    return dict(**extra, verified_pixels=external.get("correspondence_verified") is True,
                distinct=external.get("distinct_end_to_end"), latency_us=external.get("first_verified_sample_per_frame_us"),
                gates=summary["gates"], strict=summary["valid"], publications=summary["published"])


def settled_peer(text, settle):
    """Wait for the cluster's initial transition before the one ordinary menu request."""
    anchor = '    def serve(self):\n        try:\n            super().serve()'
    require(settle in (1500, 3000, 5000) and text.count(anchor) == 1, "Unsupported peer schedule")
    schedule = f'''    def schedule(self, now):
        state = self.cluster
        if (self.single and not self.requested and self.acked and self.greeted
                and self.synced and state and state["synced"] and state["state"] == 3
                and not self.request_due):
            self.request_due = now + {settle} / 1000
            self.note("menu.wait", ms={settle}, context=state["context"])
        super().schedule(now)

'''
    return text.replace(anchor, schedule + anchor)


def ready_peer(text, stable=False, age_ms=0):
    """Wait for a live two-way BC state before the only menu selection, keeping link traffic intact."""
    anchor = '    def serve(self):\n        try:\n            super().serve()'
    require(text.count(anchor) == 1, "Unsupported peer profile")
    schedule = '''    def note(self, event, **data):
        if event == "id2":
            self.last_display = time.monotonic_ns() // 1000
        super().note(event, **data)

    def bc_sample(self, now_us):
        if (not self.acked or not self.greeted or not self.synced or self.request
                or self.context != 176 or not self.cluster
                or self.cluster != dict(state=3, context=177, view=0, focus=1, synced=True)
                or not 0 <= now_us - getattr(self, "last_display", 0) <= 2_500_000):
            return None
        try:
            row = json.loads((self.path.parent / "fpk.json").read_bytes())
        except (FileNotFoundError, json.JSONDecodeError):
            return None
        if (row["ready"] and 0 <= now_us - row["host_us"] <= 2_500_000
                and all(row[name]["sync"] and row[name]["ack"] and row[name]["beats"] >= 3
                        and row[name]["display"] == dict(state=3, context=ctx, view=view, focus=1)
                        for name, ctx, view in (("J285", 177, 0), ("P3853", 176, 1)))):
            return row

    def schedule(self, now):
        if self.single and not self.requested:
            row = self.bc_sample(time.monotonic_ns() // 1000)
            self.request_due = now if row else float("inf")
            if row:
                self.note("menu.ready", sample=row, id2_us=self.last_display)
        super().schedule(now)

'''
    if stable:
        anchor_time = "self.last_display = time.monotonic_ns() // 1000"
        require(schedule.count(anchor_time) == 1, "Unsupported BC schedule")
        schedule = schedule.replace(anchor_time, f'{anchor_time} if data.get("value") == "{STABLE_BC}" else 0')
    if age_ms:
        note = "        super().note(event, **data)"
        test = "    def bc_sample(self, now_us):"
        require(not stable and age_ms in (3000, 5000) and schedule.count(note) == schedule.count(test) == 1,
                "Unsupported BC age rule")
        schedule = schedule.replace(note, note + f'''
        if event == "id2":
            if data.get("value") != "{INITIAL_BC}":
                self.bc_since = 0
            elif not getattr(self, "bc_since", 0):
                self.bc_since = time.monotonic_ns() // 1000''')
        schedule = schedule.replace(test, test + f'''
        if not getattr(self, "bc_since", 0) or now_us - self.bc_since < {age_ms * 1000}:
            return None''')
    return text.replace(anchor, schedule + anchor)


def compact_rate_peer(text, interval):
    """Keep the original polling period on rejected offers, map-only frames and VIEW transitions."""
    anchor = '                age = feed.authorize(navigation.peer, self.root, data)'
    require(text.count(anchor) == 1 and text.count("self.due = now + (200_000 if video") == 1,
            "Unexpected CSI poll or commit code")
    return text.replace(anchor, anchor + f'''
                if "livi_view" in data and data["livi_vehicle_seq"] == 1:
                    self.due -= 200_000 - {interval}_000
                    data["compact_interval_us"] = {interval}_000''')


def prepare(cell, name, interval, out, view=False, settle=0, ready_bc=False, stable=False, age_ms=0, compact=None,
            compact_interval=None):
    with (out / "prepare.log").open("xb") as stream:
        sp.run(["lab/nav/launch", cell, name, "ready", "--prepare-only"], cwd=PROJECT,
               stdout=stream, stderr=sp.STDOUT, check=True)
    root = CELLS / cell / "root"
    require(not sp.check_output([CELL, "ps", cell]).strip(), "Cell is busy")
    sp.run(["patch", "--batch", "--forward", "--fuzz=0", "-s", "-p1"], cwd=root,
           input=(HERE / "gnav.patch").read_bytes(), check=True)
    peer = root / "lab/navigation_session.py"
    require(digest(peer) == BASE, "Wrong GNAV revision")
    if settle:
        peer.write_text(settled_peer(peer.read_text(), settle))
    if ready_bc:
        peer.write_text(ready_peer(peer.read_text(), stable, age_ms))
    if interval != 80:
        text = peer.read_text()
        old = '            self.due = now + FRAME_US\n            video = peer.context == peer.wanted != mmi_peer.CONTEXTS["computer"]'
        new = (old.splitlines()[1] + "\n"
               "            # Limit new CSI packets, including map fallback, before sampling.\n"
               f"            self.due = now + ({interval}_000 if video and navigation.livi is not None else FRAME_US)")
        require(text.count(old) == 1, "Unsupported GNAV profile")
        peer.write_text(text.replace(old, new))
    if compact_interval:
        peer.write_text(compact_rate_peer(peer.read_text(), compact_interval))
    files = ("lab/livi_frame.py", "lab/view_park.py") if view else ("lab/livi_frame.py",)
    for file in files:
        with (root / file).open("xb") as stream:
            stream.write(verify_frames.adapter_bytes(compact) if file == "lab/livi_frame.py"
                         else (HERE / Path(file).name).read_bytes())
    return {f: digest(root / f) for f in (*files, "lab/navigation_session.py", "tools/mmi_j285_lab.py")}


def guest(cell, name, interval, observer, frames, out, nonce=None, main_video=False, compact=None):
    sp.run([CELL, "exec", cell, "test", "-w", frames], check=True)
    sp.run([CELL, "room", "x86"], stdout=sp.DEVNULL, check=True)
    state = session.start(1920 if main_video else 1280, record=True, exclusive=True, a1_run=name,
                          a1_cell=cell, view_nonce=nonce, wayland_video=main_video)
    row = session.identity()
    require(row["run"] == state["run"], "Source identity changed")
    data = session.dirs(row)[1] / "data"
    save(out / "source.json", dict(run=row["run"], data=str(data), a1=name))
    try:
        view = view_park.binding(cell, name, row["run"], nonce) if nonce else None
        require(row.get("view") == view, "Incorrect VIEW source")
        if not main_video:
            session.ask({"op":"media"}, row, timeout=16)
            end = time.monotonic() + 8
            while not (frames / "1.bin").is_file() and time.monotonic() < end:
                time.sleep(.05)
            require((frames / "1.bin").is_file(), "No source frame")
        command = [CELL, "exec", cell, "env", "A3_LIVI_FRAME=" + str(frames / "current.bin"),
                   "lab/nav-bench", name, "0", "87", "--capture-ms", "100", "--observer", observer,
                   "--hypothesis", "Verify a dual LIVI desktop and the stationary J285 GNAV A1 path together",
                   "--control", "L9802 80ms and L9803 200ms. Standalone TCG D2 GNAV, no Audi MMI",
                   "--variable", f"Lab VSS tachometer in Park with local music. CSI {interval}ms, observer {observer}"]
        if view:
            source = session.dirs(row)[0] / "view-park.json"
            command[5:5] = ["A3_VIEW_PARK=" + json.dumps(view), "A3_VIEW_SOURCE=" + str(source)]
            command[-1] = f"{view_park.CONTRACT} {nonce} session {row['run']}, CSI {interval}ms, observer {observer}"
        if main_video and not view:
            command[-1] = f"Parked LIVI Main Zaffiro30 via Weston, CSI {interval}ms, observer {observer}"
        save(out / "guest.json", list(map(str, command)))
        with (out / "guest.log").open("xb") as log:
            if view or main_video:
                with sp.Popen(command, cwd=PROJECT, stdout=log, stderr=sp.STDOUT) as result:
                    run_dir = CELLS / cell / "root/.local-mmi/linux/runs" / name
                    if main_video:
                        try:
                            movie = a1_movie.start(result, run_dir, row)
                        except (OSError, RuntimeError, ValueError, TypeError, KeyError, sp.SubprocessError) as error:
                            movie = dict(error=str(error))
                        save(out / "movie-start.json", movie)
                    if view:
                        trace = dict(cell=cell, run=name, clock=verify_frames.CLOCK, binding=view)
                        try:
                            require(not main_video or "error" not in movie, "Movie start failed before VIEW")
                            capture_view(result, run_dir, command[-1], source, trace, compact)
                        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
                            trace["error"] = str(error)
                        finally:
                            save(out / "view.json", trace)
                returncode = result.returncode
            else:
                returncode = sp.run(command, cwd=PROJECT, stdout=log, stderr=sp.STDOUT).returncode
        save(out / "guest-exit.json", returncode)
        if session.inspect(row):
            session.ask({"op":"check"}, row)
    finally:
        session.stop(row["run"])
        if (data / "capture.log").is_file():
            with (out / "capture.log").open("xb") as target:
                target.write((data / "capture.log").read_bytes())
    return row, returncode


def run(args):
    cell, name = args.cell, args.run
    require(re.fullmatch(r"[A-Z][A-Z0-9]{1,11}", cell) and re.fullmatch(r"L\d{3,5}", name, re.ASCII),
            "Use a cell ID and an L-number")
    require(not os.getenv("A3_CELL") and not os.getenv("A3_CELLS") and not sys.flags.optimize
            and not {"A3_VIEW_PARK", "A3_VIEW_SOURCE"} & os.environ.keys(),
            "Run in the host lab with Python checks enabled")
    out = LAB / "evidence" / name
    root = CELLS / cell / "root/.local-mmi/linux/runs" / name
    raw = session.RUNDIR / ("a3-livi-" + name)
    target = ARCHIVE / (name + ".tar.zst")
    require(shutil.disk_usage(session.RUNDIR).free > 8 << 30, "Need 8 GiB of free private tmpfs")
    require(ARCHIVE.is_dir(), "Frame archive is missing")
    mounts = sp.check_output(["findmnt", "-rn", "-o", "FSTYPE", "-T", ARCHIVE], text=True).splitlines()
    require(mounts and mounts[-1] in ("nfs", "nfs4"), "Frame archive is not mounted")
    report = dict(cell=cell, run=name, evidence=str(out), source="LIVI NATIVE", input="SIMULATED",
                  instrument="ORIGINAL AUDI", classification="HYBRID", iphone=False, p3853=False)
    view_plan = VIEW_PLAN.copy()
    if args.reproject:
        require(args.view_once, "--reproject requires --view-once")
        report["reproject"] = True
    if args.compact:
        require(args.view_once and args.navi_ready, "Compact placement requires --view-once --navi-ready")
        view_plan["compact_xywh"] = list(verify_frames.COMPACT[args.compact])
    if args.compact_csi_ms:
        require(args.main_video and args.compact and args.csi_ms == 200 and args.reproject,
                "--compact-csi-ms requires a verified Compact video experiment starting at 200 ms")
        report["compact_csi_ms"] = args.compact_csi_ms
    if args.main_video:
        require(not args.view_once or (args.compact and args.reproject),
                "Main video with VIEW requires --navi-ready, a Compact placement and --reproject")
        report["main_video"] = a1_movie.PLAN
    if args.navi_ready:
        report["navi_ready"] = True
    if args.bc_stable:
        require(args.navi_ready, "--bc-stable requires --navi-ready")
        report["bc_stable"] = True
    if args.bc_age_ms:
        require(args.navi_ready, "--bc-age-ms requires --navi-ready")
        report["bc_age_ms"] = args.bc_age_ms
    if args.verify:
        root = closed_run.directory(cell, name)
        plan = get(out / "plan.json")
        require(plan.get("navi_ready", False) == args.navi_ready, "Different menu selection rule")
        require(plan.get("bc_stable", False) == args.bc_stable, "Different BC status rule")
        require(plan.get("bc_age_ms", 0) == args.bc_age_ms, "Different BC age rule")
        require(plan.get("compact_csi_ms") == args.compact_csi_ms, "Different Compact CSI period")
        require(not plan.get("reproject") or args.reproject, "Use --reproject for the recorded sampling rule")
        require(plan["run"] == name and plan["cell"] == cell
                and args.main_video == ("main_video" in plan) == os.path.lexists(out / "movie-start.json"),
                "Use the same Main capture mode as the recorded session")
        require(not args.navi_settle_ms or args.navi_settle_ms == plan.get("navi_settle_ms", 0),
                "Requested hold differs from the recorded session")
        report["navi_settle_ms"] = plan.get("navi_settle_ms", 0)
        view = args.view_once
        require(view == os.path.lexists(out / "view.json"), "Use the explicit VIEW contract for a VIEW archive")
        if view:
            plan = get(out / "plan.json")
            require(plan["run"] == name and plan["cell"] == cell
                    and plan["view_once"] == dict(view_plan, nonce=plan["view_once"]["nonce"]), "Unexpected VIEW plan")
            require("source_age_limit_us" not in plan or plan["source_age_limit_us"] == verify_frames.AGE_US,
                    "Different source age rule")
        with locked("benchmark"), tempfile.TemporaryDirectory(dir=session.RUNDIR) as tmp:
            checksum = (out / "archive.sha256").read_text()
            require(checksum == f"{digest(target)}  {target.name}\n", "Unexpected archive SHA-256")
            sp.run(["tar", "--zstd", "-xf", target, "--no-same-owner"], cwd=tmp, check=True)
            closed_frames(Path(tmp), out / "capture.log")
            proof = validate(root, Path(tmp), out, view=view, main_video=args.main_video)
            if args.reproject and not plan.get("reproject"):
                require(view and not args.main_video, "Supplemental replay expects a closed music VIEW archive")
                report["supplemental"] = validate(root, Path(tmp), out, view=True, supplemental=True,
                                                  write=not os.path.lexists(out / "proof-bilinear"))
        if view:
            source_run = proof["view"]["binding"]["session"]
            original = get(session.SESSIONS / source_run / "report.json")
            require(original["run"] == source_run and original.get("ok") is True
                    and original["source"] == "SIMULATED" and original["renderer"] == verify_frames.EXTERNAL,
                    "Unverified source report")
        accepted = proof["strict"] and (not view or proof["view"]["ok"])
        if args.main_video:
            original = get(session.SESSIONS / proof["main_video"]["session"] / "report.json")
            require(original["run"] == proof["main_video"]["session"] and original["source"] == "SIMULATED"
                    and original["renderer"] == verify_frames.EXTERNAL, "Wrong Main source report")
            accepted = accepted and proof["main_video"]["ok"] and original.get("ok") is True
        report.update(proof)
        return dict(report, replay_matches=True, ok=accepted)
    require(not session.status()["active"], "Another LIVI session is active")
    for path in (CELLS / cell, raw, target, target.with_suffix(".zst.sha256"), target.with_suffix(".partial"), out):
        require(not os.path.lexists(path), f"Select a new cell and run. Existing path {path}")
    verify_payload()
    require(shutil.disk_usage(PROJECT).free > 10 << 30, "Need at least 10 GiB of local space")
    report.update(csi_ms=args.csi_ms, observer=args.observer, guest_s=87, clock="CLOCK_MONOTONIC",
                  navi_settle_ms=args.navi_settle_ms)
    if args.view_once:
        report["view_once"] = dict(view_plan, nonce=os.urandom(16).hex())
        report["source_age_limit_us"] = verify_frames.AGE_US
    if not args.execute:
        sp.run(["lab/nav/launch", cell, name, "ready"], cwd=PROJECT, stdout=sp.DEVNULL, check=True)
        return dict(report, plan_only=True)
    with locked("benchmark"):
        out.mkdir(mode=0o700, parents=True)
        save(out / "plan.json", report)
        report["code"] = prepare(cell, name, args.csi_ms, out, args.view_once, args.navi_settle_ms,
                                 args.navi_ready, args.bc_stable, args.bc_age_ms, args.compact, args.compact_csi_ms)
        raw.mkdir(mode=0o700)
        row, code = guest(cell, name, args.csi_ms, args.observer, raw, out,
                          report.get("view_once", {}).get("nonce"), args.main_video, args.compact)
        report.update(session=row["run"], returncode=code)
        if args.view_once and get(out / "view.json").get("error"):
            # A failed controller must leave a durable negative result as well as the raw frames.
            report.update(ok=False, strict=False, verified_pixels=False, view=get(out / "view.json"))
            if any(raw.iterdir()):
                archive(raw, target, out)
            else:
                report["capture_empty"] = True
                raw.rmdir()
            save(out / "result.json", report)
            return report
        if args.main_video and not any(raw.iterdir()):
            report.update(ok=False, capture_empty=True, error=get(out / "movie-start.json").get(
                "error", "Main did not publish a video frame"))
            # Keep the trigger, guest and observer failures distinct even if observation ended early.
            if code:
                report["observer_error"] = "Guest stopped before validation. Inspect guest.log"
                report.update(strict=False, verified_pixels=False)
            else:
                try:
                    report.update(validate(root, raw, out, write=True))
                except (OSError, ValueError, RuntimeError, KeyError) as error:
                    report.update(strict=False, verified_pixels=False, observer_error=str(error))
            save(out / "result.json", report)
            raw.rmdir()
            return report
        try:
            proof = validate(root, raw, out, write=True, view=args.view_once, main_video=args.main_video)
            report.update(proof)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, sp.SubprocessError) as error:
            report.update(ok=False, strict=False, verified_pixels=False, verification_error=str(error))
            save(out / "result.json", report)
            raise
        finally:
            archive(raw, target, out)
        source = evidence.report(row["run"], export=True)
        report.update(livi_ok=source["ok"], source_video=source["video"]["path"],
                      ok=code == 0 and proof["strict"] and source["ok"] and (not args.view_once or proof["view"]["ok"]))
        if args.main_video:
            report["ok"] = report["ok"] and proof["main_video"]["ok"]
            report["hybrid_video"] = a1_movie.export(root, out, proof["main_video"], report["ok"])
        save(out / "result.json", report)
        return report
