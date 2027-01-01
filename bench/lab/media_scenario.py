"""Run scenario D on the active Linux bench.
Verify each step through P3853 RUDI and retain incomplete attempts.
"""
import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

# Track 7 lasts almost 16 seconds, leaving room for pause and resume.
PLAN = ("usb 6", "next", "pause", "play", "fm 2", "usb 7")


def now_us():
    return time.monotonic_ns() // 1000


async def route(player, kind):
    from mmi_j285_board import media_id

    service = "/entertainmentcontrol"
    target, = (t for t in await player.request(service, "/targets") if t.get("type") == "MAIN")
    group_id = media_id(target.get("activeGroup"))
    group, = (g for g in await player.request(service, "/groups") if g.get("id") == group_id)
    source_id = media_id(group.get("activeSource"))
    source, = (s for s in await player.request(service, "/sources") if s.get("id") == source_id)
    expected = "MEDIA" if kind == "USB" else "TUNER"
    if (group.get("relatedTargetType") != "MAIN" or group.get("type") != expected
            or group.get("initializing") is True or source.get("relatedTargetType") != "MAIN"
            or source.get("relatedGroupType") != expected or source.get("type") != kind
            or source.get("sourceState") != "ACTIVE" or source.get("activationState", "ACTIVE") != "ACTIVE"
            or type(source.get("deviceIndex")) is not int or source["deviceIndex"] != 0
            or (kind == "USB" and source.get("mediaType") != "MASS_STORAGE_DEVICE")):
        raise RuntimeError(f"MAIN does not have an active {expected} {kind} source")
    return {"target_id": media_id(target), "group": expected, "group_id": group_id, "source": kind,
            "source_id": source_id, "sourceState": source["sourceState"], "deviceIndex": source["deviceIndex"],
            "activationState": source.get("activationState"), "player_id": media_id(source.get("player"))}


async def readback(player, kind):
    """Bracket each content sample with two independent reads of MAIN's active route."""
    from mmi_j285_board import media_id

    before = await route(player, kind)
    if kind == "USB":
        # MMIPlayer.track checks the 10-entry catalog, filename, index and time bounds.
        row = await player.track(before["player_id"])
        fields = ("fileName", "playviewListEntryIndex", "playbackState", "currentPlaytime",
                  "totalPlayTime", "numberOfPlayviewListEntries")
    else:
        if media_id(await player.fm_entry("/tuners")) != before["player_id"]:
            raise RuntimeError("The FM tuner differs from the active player")
        row = await player.fm_entry("/stations")
        fields = ("name", "frequencyKhz", "isSelected")
    sample = dict(before, host_us=now_us(), **{key: row[key] for key in fields})
    if await route(player, kind) != before:
        raise RuntimeError("MAIN changed during readback")
    return sample


async def usb_catalog(player, source, step, number):
    """Wait out two observed USB publication delays. Only repeat reads."""
    from mmi_j285_board import media_id

    player_id = media_id(source.get("player"))
    updates = [op for op in step["operations"] if op["service"] == "/media"]
    phase = "index" if updates else "catalog"
    for attempt in range(5):
        rows = await player.retrieve("/media", "/players")
        row, = (r for r in rows if r.get("id") == player_id)
        index = row.get("playviewListEntryIndex")
        count = row.get("numberOfPlayviewListEntries")
        if not updates:
            # MAIN can already report PLAYING before the first track list arrives.
            pending = count is None and index is None
            if not pending:
                step["usb_start_index"] = index
        else:
            # The target file can appear one read before its index changes.
            op = updates[-1]
            elapsed = row.get("currentPlaytime")
            pending = (op["path"] == "/players/" + player_id and op["command"] == "update"
                       and op.get("response") == "accepted" and type(count) is int and count == 10
                       and type(index) is int and type(elapsed) is int and elapsed == 0
                       and index == step["usb_start_index"] and index != number - 1
                       and row.get("fileName") == f"TRACK{number:02}.WAV")
        if not pending or row.get("playbackState") != "PLAYING":
            if attempt:
                active = await route(player, "USB")
                if active["source_id"] != media_id(source) or active["player_id"] != player_id:
                    raise RuntimeError("The USB source or player changed during selection")
                step[f"{phase}_resumed_us"] = now_us()
            return rows  # MMIPlayer.track still validates the complete row.
        step.setdefault(f"{phase}_pending_us", []).append(now_us())
        if attempt < 4:
            await asyncio.sleep(.35)
    raise RuntimeError(f"The USB {phase} did not settle after selection")


def check_next(previous, path, body, stamp):
    """Do not write a second advance when the short track has already rolled over."""
    age = stamp - previous["host_us"]
    remaining = (previous["totalPlayTime"] - previous["currentPlaytime"] - 1) * 1_000_000
    expected = (previous["playviewListEntryIndex"] + 1) % 10
    if (previous["source"] != "USB" or previous["playbackState"] != "PLAYING"
            or path != "/players/" + previous["player_id"]
            or body != {"playviewListEntryIndex": expected}):
        raise RuntimeError("The active player or next track changed before the write")
    if not 0 <= age < remaining:
        raise RuntimeError("Too late to advance safely before automatic rollover")


def verify(action, number, samples, previous):
    first, last = samples[0], samples[-1]
    if action == "fm":
        if (first["isSelected"] is not True or first["name"] != f"Rai Radio {number}"
                or type(first["frequencyKhz"]) is not int or first["frequencyKhz"] != 90000 + 1000 * number):
            raise RuntimeError("Unexpected FM selection or frequency")
        if previous and previous.get("source") == "FM" and (
                previous["frequencyKhz"] == first["frequencyKhz"] or
                previous["player_id"] != first["player_id"]):
            raise RuntimeError("FM frequency change on the same tuner was not demonstrated")
        return
    index = number - 1 if action == "usb" else previous["playviewListEntryIndex"]
    if action == "next":
        index = (index + 1) % 10
    paused = action == "pause"
    for row in samples:
        if (row["playviewListEntryIndex"] != index or row["totalPlayTime"] != first["totalPlayTime"]
                or row["playbackState"] != ("PAUSED" if paused else "PLAYING")):
            raise RuntimeError(f"Unexpected USB track or playback state after {action}")
    start = first["currentPlaytime"]
    advance = last["currentPlaytime"] - start
    if (paused and advance != 0) or (not paused and advance <= 0):
        raise RuntimeError(f"Unexpected USB clock after {action}")
    if action in ("pause", "play") and (start < previous["currentPlaytime"]
                                       or first["totalPlayTime"] != previous["totalPlayTime"]):
        raise RuntimeError("USB playback lost continuity")
    if action in ("pause", "play"):
        elapsed = (first["host_us"] - previous["host_us"]) / 1e6
        if elapsed < 0 or start - previous["currentPlaytime"] > elapsed + 1:
            raise RuntimeError("USB position advanced faster than the observed clock")
    if not paused and advance > (last["host_us"] - first["host_us"]) / 1e6 + 1:
        raise RuntimeError("Unexplained jump in USB playback position")
    if action == "next":
        # Integer seconds truncate both positions. Reject an ambiguous automatic rollover.
        earliest = previous["totalPlayTime"] - previous["currentPlaytime"] - 1 + start
        if first["host_us"] - previous["host_us"] >= earliest * 1_000_000:
            raise RuntimeError("Cannot distinguish next from automatic track advance")


async def run(name, take=1, retune=False):
    from bench import LINUX, LIVE, RUNS, save
    from mmi_j285_viewer import (
        MMIPlayer,
        mmi_instance,
        parse_player,
        private_directory,
        read_private,
    )
    from mmi_telemetry import guest

    directory = RUNS / name
    active = LINUX / "active.json"
    owner = json.loads(read_private(active, 4096))
    root = Path(owner["root"])
    if (owner["run"] != name or type(owner["pid"]) is not int or owner["pid"] <= 0
            or root.parent != directory or not root.name.startswith("vm-")
            or root.resolve(strict=True) != root):
        raise ValueError("Expected the active laboratory run")
    private_directory(directory)
    private_directory(root)
    instance = mmi_instance(root)

    def check():
        os.kill(owner["pid"], 0)  # Check that the runner still exists without sending a signal.
        if (json.loads(read_private(active, 4096)) != owner
                or not instance or mmi_instance(root) != instance
                or any((LIVE / sock).resolve(strict=True) != root / sock or not (root / sock).is_socket()
                       for sock in ("r.sock", "media.sock"))):
            raise RuntimeError("Active run or paired MMI instance changed")

    @asynccontextmanager
    async def channel():
        check()
        async with guest(root / "r.sock", "http://localhost:3857") as ws:
            check()
            yield ws
        check()

    check()
    report_path = directory / ("media-scenario.json" if take == 1 else f"media-scenario-{take}.json")
    plan = (*PLAN[:4], "fm 1", *PLAN[4:]) if retune else PLAN
    report = {"scenario": "D", "run": name, "take": take, "instance": instance, "clock": "CLOCK_MONOTONIC",
              "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "firmware": "P3853 RUDI readback", "synthetic": ["MediaLab USB and playback clock", "RadioLab FM"],
              "started_us": now_us(), "status": "running", "plan": plan, "records": []}
    # Publish a complete reservation before issuing commands. Only its creator can continue.
    with tempfile.NamedTemporaryFile("w", dir=directory) as tmp:
        json.dump(report, tmp)
        tmp.flush()
        os.link(tmp.name, report_path)

    async def before_write():
        check()
        step = report["records"][-1]
        if "control" in step:
            raise RuntimeError("Unexpected write during readback")
        if step["command"] == "next" and step["write_attempts_us"]:
            raise RuntimeError("Refusing to repeat next")
        step["write_attempts_us"].append(now_us())
        save(report_path, report)

    class ObservedPlayer(MMIPlayer):
        selected_usb = None

        async def select_source(self, group_type, source_type):
            source = await super().select_source(group_type, source_type)
            self.selected_usb = source if source_type == "USB" else None
            return source

        async def retrieve(self, service, path, body=None):
            try:
                return await super().request(service, path, body=body)
            except TimeoutError:
                check()
                step.setdefault("read_timeouts", []).append({"service": service, "path": path, "host_us": now_us()})
                return await super().request(service, path, body=body)

        async def request(self, service, path, command="retrieve", body=None):
            if command == "retrieve":
                if (action == "usb" and "control" not in step and self.selected_usb is not None
                        and service == "/media" and path == "/players"):
                    return await usb_catalog(self, self.selected_usb, step, number)
                return await self.retrieve(service, path, body)
            if step["command"] == "next":
                if service != "/media" or command != "update":
                    raise RuntimeError("Unexpected write for next")
                check_next(previous, path, body, now_us())
            operation = {"service": service, "path": path, "command": command, "started_us": now_us()}
            report["records"][-1]["operations"].append(operation)
            try:
                result = await super().request(service, path, command, body)
            except TimeoutError:
                operation["response"] = "timeout"
                if service == "/entertainmentcontrol" and command == "update":
                    # The target can become active after the 4 s response deadline.
                    # Keep select_source's read loop. Never retransmit a timed-out update.
                    return
                raise
            else:
                operation["response"] = "accepted"
                return result
            finally:
                operation["finished_us"] = now_us()
                save(report_path, report)

    player = ObservedPlayer(channel, before_write=before_write)
    usb = previous = None
    try:
        for command in plan:
            check()
            action, number = parse_player(command.split())
            step = {"command": command, "issue_us": now_us(), "write_attempts_us": [], "operations": [],
                    "samples": [], "confirmed": False}
            report["records"].append(step)
            try:
                async with asyncio.timeout(35):
                    await player.control(action, number)
                step["control"] = "returned"
            except TimeoutError:
                step["control"] = "timeout"
            step["control_end_us"] = now_us()
            kind = "FM" if action == "fm" else "USB"
            for attempt in range(1 if kind == "FM" else 2):
                if attempt and command == "usb 6":
                    # The trailing MAIN check already spent part of this five-second track.
                    due = step["samples"][0]["host_us"] + 1_200_000
                    await asyncio.sleep(max(0, due - now_us()) / 1e6)
                elif attempt:
                    await asyncio.sleep(2.4)
                async with asyncio.timeout(6):
                    sample = await readback(player, kind)
                step["samples"].append(sample)
                if kind == "USB":
                    identity = (sample["target_id"], sample["group_id"], sample["source_id"], sample["player_id"])
                    if usb and identity != usb:
                        raise RuntimeError("USB source or player changed")
                    usb = identity
            verify(action, number, step["samples"], previous)
            service, prefix = (("/radio", "/tuners/") if kind == "FM" else ("/media", "/players/"))
            if not any(o["service"] == service and o["path"] == prefix + sample["player_id"]
                       and o.get("response") == "accepted" for o in step["operations"]):
                raise RuntimeError("No content command acknowledged by the observed player")
            previous = sample
            step.update(confirmed=True, confirmed_us=now_us())
            save(report_path, report)
            print(command, step["control"], "readback confirmed", flush=True)
        report["status"] = "confirmed"
    except BaseException as exc:
        report.update(status="interrupted", error=str(exc) or type(exc).__name__)
        raise
    finally:
        report["finished_us"] = now_us()
        save(report_path, report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, epilog=" -> ".join(PLAN), allow_abbrev=False)
    parser.add_argument("run", metavar="L123", help="Active run")
    parser.add_argument("--take", type=int, default=1, help="Exclusive trial number in this run")
    parser.add_argument("--retune", action="store_true", help="Require a verified FM 1 to FM 2 transition")
    args = parser.parse_args()
    if not re.fullmatch(r"L[0-9]{3,5}", args.run) or not 1 <= args.take <= 99:
        parser.error("Use a Linux run ID such as L123 and a take from 1 to 99")
    os.umask(0o077)
    from bench import RUNS
    with (RUNS / args.run / "media.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        asyncio.run(run(args.run, args.take, args.retune))
