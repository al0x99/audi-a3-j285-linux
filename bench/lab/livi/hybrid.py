"""Coordinate one local P3853/SW0088 simulation and its isolated LIVI consumer."""
import base64
import hashlib
import os
import re
import shutil
import signal
import socket
import subprocess as sp
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from itertools import pairwise

from . import evidence, session, vss
from .build import LAB, PROJECT, digest, locked, require, verify_payload
from .road_live import RoadLive

LINUX = PROJECT / ".local-mmi/linux"
RUNS = LINUX / "runs"
ROAD_TTL_US = 500_000


@contextmanager
def watch_clock(directory):
    """Measure scheduling gaps outside the QEMU process, independently of plane requests."""
    finish = threading.Event()
    stamps = []

    def observe():
        while True:
            stamps.append(time.monotonic_ns())
            if finish.wait(.05):
                return

    watcher = threading.Thread(target=observe, name="host-clock")
    watcher.start()
    try:
        yield
    finally:
        finish.set()
        watcher.join()
        result = dict(clock="CLOCK_MONOTONIC", wait_ms=50, samples=len(stamps),
                      gaps_ms=evidence.stats((b-a)/1e6 for a, b in zip(stamps, stamps[1:])),
                      late_intervals_ns=[[a, b] for a, b in zip(stamps, stamps[1:]) if b-a > 100_000_000])
        (directory / "host-clock.json").write_bytes(session.encode(result))


def _manual_continuity(records, receipts, events):
    """Bound gaps on the host monotonic clock. Reception never renews model age."""
    first, last = records[0], records[-1]
    blackouts = []
    for left, right in pairwise(receipts.values()):
        require(left["host_us"] < right["host_us"] and left["received_us"] <= right["received_us"],
                "Host driver clock reversed")
        # Only the part between feed ACKs of a gap bounded by two valid receipts.
        start = max(first["ack_ns"], (left["host_us"] + ROAD_TTL_US) * 1000)
        end = min(last["ack_ns"], right["received_us"] * 1000)
        if end > start:
            blackouts.append(dict(before=left["tick"], after=right["tick"],
                                  start_ns=start, end_ns=end, duration_ns=end-start))
    gaps = []
    for left, right in pairwise(records):
        expiry = (left["road_us"] + ROAD_TTL_US) * 1000
        if right["ack_ns"] > expiry:
            gaps.append(dict(before=left["tick"], after=right["tick"], after_expiry_ns=right["ack_ns"] - expiry))
    late = [r["tick"] for r in records if r["ack_ns"] > (r["road_us"] + ROAD_TTL_US) * 1000]
    ready = max((r["ns"] for r in events if r["event"] == "road_ready"), default=0)
    lost = [r["tick"] for r in events if r["event"] == "road_lost" and r["ns"] >= first["ack_ns"]
            and not (r["status"] == "end" and r["closed"] is True and r["ns"] >= last["ack_ns"]
                     and r["ns"] > ready)]
    samples = sum(first["tick"] <= tick <= last["tick"] for tick in receipts)
    return dict(ok=samples > 1 and not (blackouts or gaps or late or lost), driver_samples=samples,
                driver_blackouts=blackouts, feed_gaps=gaps, expired_at_ack=late, link_loss_ticks=lost)


def audit(root, manifest, data, *, version=2):
    """Match LIVI receipts to ticks, without claiming matching SPI or RUDI timestamps."""
    require(type(version) is int and version in (1, 2), "Unknown drive audit version")
    drive = manifest["drive"]
    source = root / "drives" / drive
    states = {r["tick"]:r for r in evidence.rows(source / "drive.jsonl") if r.get("type") == "state"}
    client = {r["tick"] for r in evidence.rows(source / "client.jsonl") if r["drive"] == drive
              and (version == 1 or r["tick"] in states and r["input_id"] == states[r["tick"]]["input_id"])}
    manual = manifest.get("road_manual")
    receipts = {}
    if manual:
        last_tick = 0
        path = LAB / "evidence" / root.name / "driver-receipts.jsonl"
        for ack in evidence.rows(path):
            tick = ack["tick"]
            require(ack["receiver"] == "host" and ack["source"] == "SIMULATED"
                    and ack["drive"] == drive and ack["road_run"] == root.name
                    and tick > last_tick and tick in states
                    and (ack["host_us"], ack["input_id"]) == (states[tick]["host_us"], states[tick]["input_id"])
                    and 0 <= ack["age_us"] == ack["received_us"] - ack["host_us"] <= ROAD_TTL_US,
                    "Unmatched host driver receipt")
            receipts[tick] = ack
            last_tick = tick
    records = list(evidence.rows(data / "feed.jsonl"))
    previous = previous_ack = seen = count = moving = 0
    age = []
    differences = []
    require(records and manifest["road_run"] == root.name, "No correlated road samples")
    for item in records:
        tick = item["tick"]
        require(tick > previous and item["drive"] == drive and item["road_run"] == root.name,
                "Road identity or sequence changed")
        row = states[tick]
        require(row["host_us"] == item["road_us"] and row["input_id"] == item["input_id"]
                and 0 <= item["age_us"] <= ROAD_TTL_US and not item["rejected"], "Unpaired sample")
        if version == 2:
            read_us = row["host_us"] + item["age_us"]
            require(item["sample_ns"] // 1000 <= read_us <= item["start_ns"] // 1000
                    and item["start_ns"] <= item["ack_ns"] and previous_ack < item["ack_ns"]
                    and (not previous or states[previous]["host_us"] < row["host_us"]), "Invalid feed clock")
            previous_ack = item["ack_ns"]
        target = vss.signals(row)
        different = [k for k, value in target.items() if k not in item["values"] or item["values"][k] != value]
        for key in ("speed_kmh", "tach_rpm", "selector", "gear", "oil_c", "coolant_c", "range_km", "fuel_l"):
            if row["car"][key] != item["vehicle"][key]:
                different.append(key)
        if different:
            differences.append(dict(tick=tick, keys=different))
        previous = tick
        age.append((item["ack_ns"] / 1000 - row["host_us"]) / 1000)
        seen += int(tick in client)
        count += len(target)
        moving += int(row["car"]["speed_kmh"] > 5)
    events = [r for r in evidence.rows(data / "events.jsonl") if r["event"] in ("road_ready", "road_lost")]
    interruptions = [r for r in events if r["event"] == "road_lost"]
    observed = receipts if manual else client
    missing = [r["tick"] for r in records if r["tick"] not in observed]
    matched = len(records) - len(missing)
    correct = not differences and len(records) > 1 and min(age) >= 0
    result = dict(ok=correct and matched > 0,
                  **({"also_seen_by_driver": matched, "driver_receipts": len(receipts)} if manual else {}),
                  drive=drive, sent_ticks=len(records), first_tick=records[0]["tick"], last_tick=previous,
                  moving=moving, motion_signals=count, also_seen_by_road_browser=seen,
                  model_to_feed_ack_ms=evidence.stats(age), differences=differences, interruptions=interruptions,
                  scope="Road model vs LIVI feed. J285 SPI and P3853 have independent acknowledgements.")
    if version == 1:
        return result  # Recompute the complete archived report for export.
    coverage = dict(observer="host" if manual else "browser", matched=matched, total=len(records),
                    missing_ticks=missing, complete=not missing)
    continuity = _manual_continuity(records, receipts, events) if manual else None
    if manual:
        result["ok"] = correct and coverage["complete"] and continuity["ok"]
    return dict(result, audit_version=version, correct=correct, coverage=coverage, manual_continuity=continuity)


def await_drive(root, process):
    end = time.monotonic() + 1200
    while time.monotonic() < end:
        if process.poll() is not None:
            raise RuntimeError(f"Audi session exited before linking a drive ({process.returncode})")
        drives = list((root / "drives").glob("*/drive.jsonl"))
        require(len(drives) <= 1, "Multiple drive records")
        if drives:
            drive = drives[0].parent.name
            with RoadLive(RUNS, root.name, drive) as reader:
                if reader.poll() and not reader.rejected:
                    return drive
                require(not reader.closed, f"Drive closed before LIVI startup ({reader.status})")
        time.sleep(.25)
    raise RuntimeError("Timeout waiting for the paired Audi road")


def recheck_track(owner, pending):
    """Read once, only after clearing the card. Do not select or control a source."""
    start = time.monotonic_ns()
    if not 0 <= start - pending["ns"] < 500_000_000:
        return
    try:
        row = session.ask({"op": "media", "action": "state"}, owner, timeout=.05)
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        return
    end = time.monotonic_ns()
    if (isinstance(row, dict) and row.get("ok") is True and row.get("event") == "media"
            and row.get("action") == "state" and row.get("changed") is False and row.get("sink") == "virtual"
            and type(row.get("ns")) is int and start <= row["ns"] <= end <= start + 50_000_000
            and end < pending["ns"] + 500_000_000 and row.get("track") == pending["track"]
            and row.get("source", "DISK") == "DISK" and row.get("kind", "audio") == "audio"
            and row.get("playing") is True and row.get("repeat") == "ALL"
            and type(row.get("duration_ms")) is int and row["duration_ms"] == 60_000
            and type(row.get("position_ms")) is int and 0 <= row["position_ms"] < 1000):
        return row


def relay_music(root, live, directory, *, owner=None):
    """Forward only the two lab tracks to this run's simulated music card."""
    from .sound import TRACKS

    dest = root / "phone" / "livi-media.json"
    require(dest.parent.resolve(strict=True) == dest.parent and not os.path.lexists(dest),
            "Music card endpoint occupied or outside the simulation")
    covers = {}
    for index, title in enumerate(TRACKS):
        source = live / f"front-{index}.png"
        require(source.resolve(strict=True) == source and source.is_file() and source.stat().st_size <= 140_000,
                "Unexpected lab cover")
        png = source.read_bytes()
        covers[title] = (base64.b64encode(png).decode("ascii"), hashlib.sha256(png).hexdigest())
    if owner is not None:
        require(owner.get("shared_media") is True and owner.get("road_run") == root.name
                and session.dirs(owner)[0] == live, "Mismatched music readback session")
    last = sent = -1
    ending = pending = None
    with (directory / "music.jsonl").open("xb") as log:
        while True:
            row = session.file_json(live / "media.json")
            early = None
            if pending is not None and row == pending:
                early = recheck_track(owner, pending)
                row = session.file_json(live / "media.json")
                if row != pending:
                    early = None  # A newer observation, including withdrawal, always wins.
            pending = None
            ns = row["ns"]
            require(type(ns) is int and last <= ns <= time.monotonic_ns(), "Invalid music clock")
            if ns != last or early is not None:
                if (ending and 0 < ns - last <= 1_000_000_000
                        and row["track"] in covers and row["track"] != ending
                        and row.get("source", "DISK") == "DISK" and row.get("kind", "audio") == "audio"
                        and row["playing"] is True and row.get("repeat") == "ALL"
                        and type(row["position_ms"]) is int and row["position_ms"] == 0
                        and row["duration_ms"] is None):
                    pending = row
                last = ns  # Clock of the periodic observer, independent of a readback.
                baseline = row
                if early is not None:
                    row = early
                require(row["ns"] > sent, "Regressive music readback")
                item = dict(ns=row["ns"], track=None)
                sha = None
                if (row["track"] in covers and type(row["playing"]) is bool
                        and row["duration_ms"] == 60_000 and type(row["position_ms"]) is int
                        and 0 <= row["position_ms"] <= 60_000):
                    image, sha = covers[row["track"]]
                    item.update(track=row["track"], playing=row["playing"], position_ms=row["position_ms"],
                                duration_ms=60_000, cover_png_b64=image)
                ending = None
                if (owner and item.get("playing") and item["position_ms"] >= 59_000
                        and row.get("source", "DISK") == "DISK" and row.get("kind", "audio") == "audio"
                        and type(row["duration_ms"]) is int and row.get("repeat") == "ALL"):
                    ending = item["track"]
                tmp = dest.with_suffix(".tmp")
                with tmp.open("xb") as stream:
                    stream.write(session.encode(item))
                if early is not None and session.file_json(live / "media.json") != baseline:
                    tmp.unlink()
                    continue
                tmp.replace(dest)
                sent = row["ns"]
                item.pop("cover_png_b64", None)
                if pending is not None:
                    item["recheck_pending"] = True
                if early is not None:
                    item["recheck_of_ns"] = last
                log.write(session.encode(dict(**item, published_ns=time.monotonic_ns(), cover_sha256=sha,
                                              repeat=row.get("repeat"))))
                log.flush()
            yield


def follow(root, proc, directory, record, python, host=None, shared_media=False, call_focus=False,
           *, road_seconds=600):
    drive = host.wait_ready(proc) if host else await_drive(root, proc)
    print(f"Joining {root.name}/{drive}", file=sys.stderr, flush=True)
    state = session.start(1920, record, exclusive=True, road=(root.name, drive), road_manual=bool(host),
                          shared_media=shared_media, call_focus=call_focus, road_seconds=road_seconds)
    row = session.identity()
    require(row["run"] == state["run"], "LIVI session changed")
    live, folder = session.dirs(row)
    data = folder / "data"
    (directory / "livi.json").write_bytes(session.encode(row))
    dashboard = music = None
    try:
        session.ask({"op":"media"}, row, 18)
        if shared_media:
            owner = row if os.getenv("A3_LIVI_MUSIC_RECHECK") == "1" else None
            if owner:
                require(owner["drive"] == drive, "Mismatched music readback drive")
            music = relay_music(root, live, directory, owner=owner)
        with (directory / "dashboard.log").open("xb") as log:
            dashboard = sp.Popen([python, "-B", "-m", "lab.livi.dashboard"], cwd=PROJECT,
                                 stdout=log, stderr=sp.STDOUT)
        print("Console http://127.0.0.1:3862/#hybrid", file=sys.stderr, flush=True)
        due = 0
        while proc.poll() is None:
            current = session.file_json(live / "vehicle.json")
            if current.get("closed"):
                break
            if host:
                host.check()
            if time.monotonic() >= due:
                require(dashboard.poll() is None and session.inspect(row), "LIVI or its console closed early")
                if current.get("vehicle"):
                    session.ask({"op": "road_check"}, row)
                due = time.monotonic() + 5
            if music:
                next(music)
            try:
                proc.wait(timeout=.2 if music else 5)
            except sp.TimeoutExpired:
                continue
    finally:
        try:
            if music:
                music.close()
            if dashboard is not None and dashboard.poll() is None:
                dashboard.send_signal(signal.SIGINT)
                dashboard.wait(timeout=10)
        finally:
            session.stop(row["run"])
    return row, data


def closed_evidence(root, directory, result, record):
    """Keep independent checks available when the dashboard or the video export fails."""
    phase = "identity"
    try:
        row = session.file_json(directory / "livi.json")
        require(row["road_run"] == root.name == result["run"]
                and re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", row["run"]), "Wrong recording owner")
        folder = session.SESSIONS / row["run"]
        manifest = session.file_json(folder / "manifest.json")
        data = folder / "data"
        require(manifest["external_network"] is False and all(manifest[k] == v for k, v in row.items())
                and (data / "exit.json").is_file(), "No matching closed LIVI session")
        result["livi"] = row["run"]
        phase = "road"
        result["road"] = audit(root, manifest, data)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError) as error:
        result[phase + "_error"] = str(error)
        if phase == "identity":
            return
    phase = "report"
    try:
        report = evidence.report(row["run"])
        result["livi_ok"] = report.get("ok", False)
        if record:
            phase = "video"
            evidence.report(row["run"], export=True)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, sp.SubprocessError) as error:
        result[phase + "_error"] = str(error)


def run(args, python):
    call_focus = getattr(args, "call_focus", False)
    require(not call_focus or args.shared_media, "--call-focus requires --shared-media")
    require(not (args.records and args.rcs_thread), "--records and --rcs-thread use different J285 builds")
    duration = 455 if args.tour else 600
    if args.duration is not None:
        require(not args.tour and 240 <= args.duration <= session.MAX_ROAD_SECONDS,
                "--duration requires a manual drive of 240 to 7500 seconds")
        duration = args.duration
    name = args.run
    require(re.fullmatch("L[0-9]{3,5}", name), "Expected an L-number")
    root, dest = RUNS / name, LAB / "evidence" / name
    snapshot = PROJECT.parent / "audi-a3-cells/_shared/mmi-snapshot/S02"
    movie = LINUX / "qa/projection/strada/strada.mkv"
    require(snapshot.is_dir() and movie.is_file() and python.is_file(), "Missing S02, movie or lab Python")
    for path in (root, dest, LINUX / f"{name}.start.jsonl", LINUX / "p" / ("A"+name[1:]), LINUX / "active.json"):
        require(not os.path.lexists(path), f"Occupied resource {path}")
    require(not session.status()["active"], "Another LIVI instance is running")
    verify_payload()
    reserve = session.road_reserve(duration, args.record)
    require(shutil.disk_usage(PROJECT).free > (reserve << 30), f"Paired drive requires {reserve} GiB free")
    for port in (3857, 14717, 3858, 3861, 3862):
        with socket.socket() as test:
            test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            test.bind(("127.0.0.1", port))
    cmd = ["lab/cockpit.py", name, "--tour" if args.tour else "--demo", "--central-30",
           "--capture-ms", str(args.capture_ms), "--latch", "155", "--duration", str(duration),
           "--snapshot", str(snapshot), "--movie", str(movie)]
    if args.tour:
        cmd += ["--out", str(dest / "audi")]
    if args.rcs_thread:
        cmd.append("--rcs-thread")
    if args.records:
        cmd.append("--records")
    if args.uart_delay_ms:
        require(0 < args.uart_delay_ms <= 90000, "Invalid UART delay")
        cmd += ["--uart-delay-ms", str(args.uart_delay_ms)]
    if args.min_warmup:
        require(0 < args.min_warmup <= 570, "Invalid P3853 warmup")
        cmd += ["--min-warmup", str(args.min_warmup)]
    out = dict(run=name, command=cmd, classification=["HYBRID","SIMULATED","LIVI NATIVE","ORIGINAL AUDI"],
               iphone=False, source="lab/road.py", original_firmware_edited=False,
               source_audio="Local synthetic music in LIVI. Independent of Audi media.",
               shared_media=args.shared_media, directory=str(dest))
    if call_focus:
        out["call_focus"] = True
    if not args.execute:
        return dict(out, plan_only=True)
    with locked("benchmark"):
        dest.mkdir(mode=0o700, parents=True)
        (dest / "plan.json").write_bytes(session.encode(out))
        env = dict(os.environ, A3_LIVI_FOCUS_RUN=name) if call_focus else None
        with watch_clock(dest), (dest / "cockpit.log").open("xb") as log, \
                sp.Popen(cmd, cwd=PROJECT, stdout=log, stderr=sp.STDOUT, env=env) as bench:
            try:
                try:
                    if args.tour:
                        control = nullcontext()
                    else:
                        from .driver import Driver
                        control = Driver(root, dest)
                    with control as host:
                        follow(root, bench, dest, args.record, python, host, args.shared_media, call_focus,
                               road_seconds=max(600, duration))
                except (OSError, RuntimeError, ValueError, sp.SubprocessError) as error:
                    # The underlying Audi tour can still complete when the optional mirror fails.
                    out["livi_error"] = str(error)
                    print(f"LIVI stopped: {error}. Preserving the Audi session.", file=sys.stderr, flush=True)
                out["audi_exit"] = bench.wait()
            finally:
                if bench.poll() is None:
                    bench.terminate()
        if (dest / "livi.json").is_file():
            closed_evidence(root, dest, out, args.record)
        if (dest / "audi/verification.json").is_file():
            try:
                out["verified"] = session.file_json(dest / "audi/verification.json")["passed"]
            except (OSError, KeyError, TypeError, ValueError) as error:
                out["verification_error"] = str(error)
        out["ok"] = (not any(k.endswith("_error") for k in out)
                     and out["audi_exit"] == 0 and (not args.tour or out.get("verified") is True)
                     and out.get("livi_ok") is True and out.get("road", {}).get("ok") is True
                     and (not args.tour or out["road"]["moving"] > 0))
        (dest / "result.json").write_bytes(session.encode(out))
        return out


def export(name):
    """Keep distinct host-clock updates from the raw A1 plane and the LIVI Main window."""
    from lab import plane_movie

    require(re.fullmatch("L[0-9]{3,5}", name), "Expected an L-number")
    root, dest = RUNS / name, LAB / "evidence" / name
    result = session.file_json(dest / "result.json")
    row = session.file_json(dest / "livi.json")
    require(result["run"] == row["road_run"] == name and row["record"] is True
            and result["livi"] == row["run"] and re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", row["run"]),
            "No matching LIVI recording for this run")
    folder = session.SESSIONS / row["run"]
    manifest = session.file_json(folder / "manifest.json")
    data = folder / "data"
    require(manifest["external_network"] is False and all(manifest[k] == v for k, v in row.items())
            and (data / "exit.json").is_file(), "LIVI session identity or shutdown mismatch")
    options = session.file_json(root / "experiment.json")["args"]
    require(options["name"] == name and str(options["standalone"]) == "False", "Expected paired Audi lab")
    require(result["road"] == audit(root, manifest, data, version=result["road"].get("audit_version", 1)),
            "Drive audit changed")
    until = list(evidence.rows(data / "events.jsonl"))[-1]
    require(until["event"] == "shutdown", "No recorded end of LIVI operation")
    main = [r for r in evidence.rows(data / "frames.jsonl") if r["screen"] == "main"]
    require(main and all(i == r["seq"] and r["width"] == 1280 and r["height"] == 720
                         for i, r in enumerate(main, 1)), "Unusable Main recording")
    evidence.timing(main, main[0]["sample_ns"], until["ns"])
    pubs, files = plane_movie.publications(root)
    changes = []
    for r in pubs:
        if not changes or changes[-1]["sha256"] != r["sha256"]:
            changes.append(dict(seq=r["frame"], sample_ns=r["host_us"]*1000, sha256=r["sha256"]))
    require(len(changes) > 1, "No distinct A1 updates")
    # A recording of an incomplete run stays diagnostic even if its available frames are valid.
    accepted = result.get("ok") is True and result.get("verified") is True
    if accepted:
        check = session.file_json(dest / "audi" / "verification.json")
        require(check["run"] == name and check["passed"] is True, "Missing Audi verification")
    origin = dict(run=name, livi=row["run"], passed=accepted, drive=manifest["drive"],
                  published_sha256=digest(root / "published.json"), main_log_sha256=digest(data / "frames.jsonl"),
                  source="ORIGINAL AUDI + LIVI NATIVE + SIMULATED", classification="HYBRID")
    a1 = dict(origin=origin, files=files, until_us=min(until["ns"]//1000, pubs[-1]["host_us"]))
    with locked("benchmark"):
        video = evidence.movie(data, {"a1": changes, "main": main}, 1920, a1=a1)
    return dict(ok=accepted, diagnostic=not accepted, video=video)


if __name__ == "__main__":
    try:
        outcome = export(sys.argv[1])
        sys.stdout.buffer.write(session.encode(outcome))
        sys.exit(0 if outcome["ok"] else 1)
    except (OSError, ValueError, RuntimeError, sp.SubprocessError) as error:
        print(f"hybrid: {error}", file=sys.stderr)
        sys.exit(2)
