#!/usr/bin/env python3
"""Plan or supervise one local cluster run with the road and phone browsers in the same cell."""
import argparse
from collections import Counter
import csv
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time

from adapter import CUDA_IMAGE, cuda_environment
from join import join, read, require


ROOT = Path(__file__).resolve().parents[2]
LINUX = ROOT / ".local-mmi/linux"
PY = ".local-mmi/linux/venv/bin/python"
MOVIE = "lab/nav/source.mkv"
DEFAULT_PROFILE = "k29-kvm-memo-refresh-clock-ipu-simd-scan-serial-msr-dev-dac"


def surface(args):
    values = dict(A3_CSI_MS=str(args.csi_ms), A3_CSI_OFF="0", A3_PHONE_SURFACE="audio",
                  A3_PHONE_HZ=str(args.phone_hz), A3_PHONE_RENDERER=args.renderer,
                  A3_CSI_PACING=args.csi_pacing, A3_PIN_CLIENTS="1" if args.pin_clients else "0")
    if args.cluster_hz is not None:
        values["A3_CLUSTER_HZ"] = str(args.cluster_hz)
    if args.ultra_hz is not None:
        values["A3_ULTRA_HZ"] = str(args.ultra_hz)
    if args.movie_fps is not None:
        values["A3_MOVIE_FPS"] = str(args.movie_fps)
    return values


def plan(args, run):
    scenario = Path(__file__).with_name("SCENARIO").read_text().strip().split(",")
    # Only the road page owns SPI. Keep L8109's timed media, map and call transitions.
    phone = [step for step in scenario if ":drive=" not in step]
    shots = [5, 15, 26, 30, 37, 47, args.drive_seconds + 20]
    extra, parking = [], []
    full = args.target == "cpu-full"
    cuda = args.target == "cuda"
    if full and not args.movie:
        phone = ["2:content=music", "9:act=next", "18:content=map", "38:act=call", "45:act=answer",
                 "54:act=hangup", "66:content=music", "72:act=next", "92:content=map"]
        shots = [2, 10, 24, 36, 42, 48, 56, 70, 84, 100, 124]
    if args.movie:
        offset = args.park_seconds - 6
        phone = ["2:content=video"] + [f"{int(t) + offset}:{cmd}" for t, cmd in (s.split(":", 1) for s in phone)]
        extra = ["--phone-movie", args.movie]
        parking = ["--park-seconds", str(args.park_seconds), "--phone-dir", str(run)]
        shots = [5, 12, 21, 30, args.park_seconds - 1] + [offset + t for t in (15, 26, 30, 37, 47, args.drive_seconds + 20)]
    mode = ["--accel", "tcg", "--cpu", "default", "--clock-divisor", "1",
            "--pin-host-threads", "--rcs-thread", "--raster", "cuda", "--raster-image", CUDA_IMAGE,
            "--raster-check", "0"] if cuda else ["--capture-ms", "100"]
    if full:
        mode += ["--instrument-ms", "1000"]
    if args.instrument_cadence_ms != 100:
        mode += ["--instrument-cadence-ms", str(args.instrument_cadence_ms)]
    if args.road_publish_ms != 80:
        mode += ["--road-publish-ms", str(args.road_publish_ms)]
    preset = {"cuda": "kvm", "cpu": "tcg-kss", "cpu-full": "tcg"}[args.target]
    timeout = "95" if full else "65"
    home = run / "dual"
    # Keep road rendering off the cores used by the four vCPUs, main loop and RCS.
    client_prefix = ["taskset", "--cpu-list", "12-23"]
    road_prefix = client_prefix if args.pin_road or args.pin_clients else []
    desk_prefix = client_prefix if args.pin_clients else []
    return {
        "runner": ["lab/quick", args.name, preset, str(args.seconds),
                   "Measure simultaneous A1 and phone browser acknowledgements during a simulated drive",
                   "L8109" if cuda else "CPU control", "Shared A1 and CSI rings with road-owned SPI",
                   *mode, "--phone", ",".join(phone), "--phone-road", "--live-bus", "--csi-ring", *extra],
        "road": [*road_prefix, PY, "-B", "lab/road_driver.py", str(home / "road"), "--port", "3861",
                 "--data-dir", str(run / "drives"), "--seconds", str(args.drive_seconds),
                 "--ready-timeout", timeout, "--run", args.name, "--no-wheel", "--quality", "0.6",
                 *(["--scene-divisor", str(args.scene_divisor)] if args.scene_divisor != 1 else []),
                 "--every", "6" if full else "15", *parking],
        "desk": [*desk_prefix, PY, "-B", "lab/phone/shots.py", "http://127.0.0.1:3858/", str(home / "desk"),
                 *map(str, shots), "--native", "--wait", timeout],
    }


def environment(args):
    env = os.environ.copy()
    for key in ("A3_CLUSTER_HZ", "A3_ULTRA_HZ", "A3_MOVIE_FPS"):
        env.pop(key, None)
    env.update(surface(args), PYTHONDONTWRITEBYTECODE="1", OPENBLAS_NUM_THREADS="1")
    if args.target == "cuda":
        cuda_environment(env, ROOT, args.movie)
    if args.movie:
        clip = (ROOT / args.movie).resolve(strict=True)
        require(clip.is_relative_to(ROOT / "lab") and clip.is_file() and all(shutil.which(name, path=env["PATH"])
                for name in ("ffmpeg", "ffprobe")), "Missing local movie, ffmpeg or ffprobe")
        if args.movie_fps:
            rate = subprocess.check_output(["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
                    "-select_streams", "v:0", "-show_entries", "stream=avg_frame_rate",
                    "-of", "csv=p=0", str(clip)], env=env, text=True, timeout=15).strip()
            require(rate == f"{args.movie_fps}/1", "The movie must have the requested native rate")
    return env


def capabilities(target, instrument_cadence_ms):
    profile = os.environ.get("A3_PROFILE") or DEFAULT_PROFILE
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", profile), "Invalid local QEMU profile")
    binary = LINUX / "bin" / profile / "qemu-system-x86_64"
    fields = ["x-lab-bus", "x-csi-ring", "x-rcs-thread"]
    if instrument_cadence_ms != 100:
        fields.append("x-instrument-cadence-ms")
    if target == "cuda":
        fields.extend(("x-raster", "x-raster-image", "x-raster-check"))
    with binary.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as executable:
        missing = [k for k in fields if executable.find(k.encode() + b"\0") < 0]
        digest = hashlib.sha256(executable).hexdigest()
    require(not missing, f"{profile} is missing QEMU properties: {', '.join(missing)}")
    print("Local binary exposes", ", ".join(fields), flush=True)
    return dict(profile=profile, sha256=digest, properties=fields)


def terminate(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(12)
        except ProcessLookupError:
            process.wait()
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def wait_for_run(runner, run):
    limit = time.monotonic() + 50
    while runner.poll() is None and time.monotonic() < limit:
        try:
            active = read(LINUX / "active.json")
            if active["run"] == run.name and os.getsid(active["pid"]) == runner.pid:
                options = read(run / "experiment.json")["args"]
                require(all(options[k] == "True" for k in ("phone_road", "live_bus", "csi_ring", "input")),
                        "The active runner does not own all required streams")
                return
        except (FileNotFoundError, ProcessLookupError):
            pass
        time.sleep(.1)
    raise ValueError(f"No matching active runner for {run.name}, exit={runner.poll()}")


def capture(args, run, commands):
    require(os.environ.get("A3_CELL") or os.environ.get("A3_OUT"), "Execute inside a prepared lab cell")
    require(not run.exists(), "Use a fresh run identifier")
    if args.pin_road or args.pin_clients:
        require(shutil.which("taskset") and set(range(12, 24)) <= os.sched_getaffinity(0),
                "Pinned road rendering requires taskset and CPUs 12..23")
    engine = capabilities(args.target, args.instrument_cadence_ms)
    env = environment(args)
    for port in (3858, 3861):
        with socket.socket() as test:
            test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            test.bind(("127.0.0.1", port))
    home = run / "dual"
    processes = {}
    summary = dict(run=args.name, target=args.target, engine=engine, environment=surface(args), commands=commands,
                   clock="CLOCK_MONOTONIC", start_us=time.monotonic_ns() // 1000)
    if args.movie:
        with (ROOT / args.movie).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        summary["movie"] = dict(path=args.movie, sha256=digest,
                                park_seconds=args.park_seconds)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.default_int_handler)
    created = False
    try:
        runner = processes["runner"] = subprocess.Popen(commands["runner"], cwd=ROOT, env=env, start_new_session=True)
        wait_for_run(runner, run)
        home.mkdir()
        created = True
        for key in ("road", "desk"):
            with (home / f"{key}.log").open("xb") as log:
                processes[key] = subprocess.Popen(commands[key], cwd=ROOT, env=env, start_new_session=True,
                                                  stdout=log, stderr=subprocess.STDOUT)
        runner.wait(timeout=args.seconds + 110)
        # Give both drivers time to close logs after the runner has stopped its local servers.
        end = time.monotonic() + 5
        for process in processes.values():
            process.wait(timeout=max(0, end - time.monotonic()))
    finally:
        for process in reversed(processes.values()):
            terminate(process)
        summary.update(end_us=time.monotonic_ns() // 1000, exits={k: p.returncode for k, p in processes.items()})
        if created:
            with (home / "session.json").open("x") as stream:
                json.dump(summary, stream, indent=2)
        print("Process exit codes", summary["exits"], flush=True)
    require(not any(summary["exits"].values()), "Runner or browser failed; inspect the saved logs")
    require(not (read(run / "exceptions.json") or "Requesting reset" in (run / "console").read_text(errors="replace")),
            "Guest exception or reset; evidence preserved")
    info = read(home / "road/report.json")
    require(info["transport"] == "bus" and info["run"] == args.name and info["frame_count"] > 0,
            "Missing bus-backed road drive")
    require("desk error" not in (home / "desk.log").read_text(errors="replace"), "Desk browser exception")
    with (run / "phone-streams.csv").open() as stream:
        pages = {r["kind"] for r in csv.DictReader(stream) if 0 < int(r["b_us"]) <= int(r["c"])}
    require({"desk0", "desk3"} <= pages, "Missing central or A1 desk acknowledgements")
    print("Capture complete. Run --verify against the returned archive for pixel and timing checks.")


def display_triggers(run, csi_ms):
    """Reconcile the phone's trigger with the DMA receipt and the independent A1 archive."""
    phone = read(run / "phone-a1.json")
    rows = read(run / "phone-source.json")
    stats = phone["csi"]
    fallback = max(csi_ms, 100)
    require(phone["run"] == run.name and stats["mode"] == "display" and stats["min_ms"] == csi_ms
            and stats["fallback_ms"] == fallback and rows, "Invalid display pacing configuration")
    keys = ("attachment", "latch", "sequence", "frame", "committed_us")
    samples = {tuple(s[k] for k in keys): s for s in phone["samples"]}
    publications = {(p["frame"], p["monotonic_us"], p["latch"], p["latch_us"]): p["sha256"]
                    for p in read(run / "published.json") if p["plane"] == "A1"}
    counts = Counter(r["csi_trigger"] for r in rows)
    gaps = [b["host_us"] - a["host_us"] for a, b in zip(rows, rows[1:])]
    require(counts["startup"] == 1 and counts["display"] > 0 and rows[0]["csi_trigger"] == "startup"
            and len(rows) == stats["offers"] and min(gaps) == stats["min_gap_us"] and max(gaps) == stats["max_gap_us"]
            and all(counts[k] == stats[k] for k in ("startup", "display", "timeout", "fixed")),
            "CSI offer counters disagree")
    previous = (0, 0)
    timed = 0
    for before, row in zip(rows, rows[1:]):
        sent = before["sent_us"]
        require(sent + csi_ms * 1000 <= row["host_us"] <= row["sent_us"], "CSI pacing violation")
        if row["csi_trigger"] == "timeout":
            require(row["host_us"] >= sent + fallback * 1000, "Early CSI fallback")
            continue
        require(row["csi_trigger"] == "display", "Unexpected CSI trigger")
        key = tuple(row["a1_" + k] for k in keys)
        sample = samples.get(key)
        latch_us = row["a1_latch_us"]
        require(sample and key[:2] > previous and sample["dma_verified"] and sample["dma_pages"] == 1350
                and sample["scan_crc"] == sample["crc32"] and sent < latch_us == sample["latch_us"]
                and latch_us <= sample["scanned_us"] <= key[4] <= row["host_us"]
                and publications.get((key[3], key[4], key[1], latch_us)) == sample["sha256"],
                f"Unverified A1 trigger for CSI frame {row['frame']}")
        if "csi_trigger_us" in row:
            stamp = row["csi_trigger_us"]
            require(sent + csi_ms * 1000 <= stamp <= row["host_us"] and 0 <= stamp - key[4] <= fallback * 1000,
                    "Stale A1 trigger")
            timed += 1
        previous = key[:2]
    return dict(stats, verified_latches=counts["display"], verified_ages=timed)


def verify(args, run):
    session = read(run / "dual/session.json")
    require(session["target"] == args.target and session["run"] == args.name, "Session or target mismatch")
    require(session["exits"] == dict(runner=0, road=0, desk=0), "Incomplete capture")
    require(not read(run / "exceptions.json") and "Requesting reset" not in (run / "console").read_text(errors="replace"),
            "Guest exception or reset; do not certify this capture")
    effective = read(run / "experiment.json")["args"]
    require(int(effective.get("instrument_cadence_ms", 100)) == args.instrument_cadence_ms
            and int(effective.get("road_publish_ms", 80)) == args.road_publish_ms,
            "The SPI and road periods must match the measured run")
    require(effective["profile"] == session["engine"]["profile"] and effective["accel"] == "tcg"
            and all(effective[k] == "True" for k in ("phone_road", "live_bus", "csi_ring", "input")),
            "Unexpected effective runner options")
    if args.target == "cuda":
        from adapter import CPU_IDS, MAIN
        assignments = read(run / "affinity.json")
        require(effective["clock_divisor"] == "1" and effective["cpu"] == "default"
                and effective["pin_host_threads"] == "True" and effective["raster_check"] == "0",
                "Unexpected CUDA profile")
        require(any(set(cpus) == MAIN for _, cpus in assignments.values()), "Missing main-loop affinity")
        for task, expected in CPU_IDS.items():
            if not task.endswith("/KVM"):
                matching = [set(cpus) for name, cpus in assignments.values() if name == task]
                require(matching and all(cpus == expected for cpus in matching), f"Affinity mismatch for {task}")
    elif args.target == "cpu-full":
        require(effective["observer"] == "full" and effective["clock_divisor"] == "2"
                and effective["instrument_ms"] == "1000", "Unexpected full observer profile")
    event = next((e for e in read(run / "phone-events.json") if e["name"] == "phone.surface"), {})
    require(event.get("run") == run.name and event.get("live_bus") and event.get("road")
            and str(event["csi_ms"]) == session["environment"]["A3_CSI_MS"] == str(args.csi_ms)
            and str(event["phone_hz"]) == session["environment"]["A3_PHONE_HZ"] == str(args.phone_hz),
            "The phone and CSI rates must match the measured run")
    env = session["environment"]
    require(event.get("csi_pacing", "fixed") == env.get("A3_CSI_PACING", "fixed") == args.csi_pacing,
            "CSI pacing mode mismatch")
    triggers = display_triggers(run, args.csi_ms) if args.csi_pacing == "display" else None
    require(str(event.get("movie_fps")) == str(env.get("A3_MOVIE_FPS")) == str(args.movie_fps),
            "Movie decoder clock mismatch")
    require(env.get("A3_PIN_CLIENTS", "0") == str(int(args.pin_clients)), "Client CPU option mismatch")
    if args.pin_clients:
        require(all(session["commands"][k][:3] == ["taskset", "--cpu-list", "12-23"] for k in ("road", "desk"))
                and read(run / "client-affinity.json") == {"head_unit": list(range(12, 24)),
                                                            "road": list(range(12, 24))},
                "Client affinity mismatch")
    require(event.get("renderer", "serial") == env.get("A3_PHONE_RENDERER", "serial") == args.renderer
            and all(str(event.get(key)) == str(env.get("A3_" + key.upper())) == str(getattr(args, key))
                    for key in ("cluster_hz", "ultra_hz")),
            "Secondary display or renderer configuration mismatch")
    road_args = session["commands"]["road"]
    require((road_args[:3] == ["taskset", "--cpu-list", "12-23"]) == (args.pin_road or args.pin_clients),
            "Road CPU command mismatch")
    requested = int(road_args[road_args.index("--scene-divisor") + 1]) if "--scene-divisor" in road_args else 1
    actions = [json.loads(line) for line in (run / "dual/road/actions.jsonl").read_text().splitlines()]
    applied = [a.get("scene_divisor", 1) for a in actions if a["type"] == "ready"]
    require(requested == args.scene_divisor and applied == [requested], "Synthetic scene divisor mismatch")
    report = read(run / "dual/road/report.json")
    require(re.fullmatch(r"\d{8}T\d{12}Z", report["drive"]), "Invalid drive identifier")
    require(report["run"] == run.name and report["transport"] == "bus" and report["complete"]
            and report["offline"] is False, "Incomplete or mismatched road report")
    result = join(run, run / "drives" / report["drive"], require_rtx=args.target == "cuda", phone=True)
    require(result["transport"] == "bus" and result["browser"]["n"] == report["frame_count"],
            "The road log and bus report disagree")
    result["source_config"] = session["environment"]
    result["scene_divisor"] = requested
    result["road_scene_hz"] = report["road_fps"]
    result["input_timing"] = report["input_timing"]
    result["pedal_to_needle_ms"] = report["pedal_to_needle_ms"]
    result["engine"] = session["engine"]
    result["instrument_cadence_ms"] = args.instrument_cadence_ms
    result["road_publish_ms"] = args.road_publish_ms
    result["csi_pacing"] = args.csi_pacing
    if triggers:
        result["csi_triggers"] = triggers
    result["movie_fps"] = args.movie_fps
    result["pin_clients"] = args.pin_clients
    phone = result["phone"]
    result["validated"] = dict(road_a1=True, shared_a1=bool(phone["shared_a1"]["frames"]),
                               phone_on_a1=bool(phone["marked_paints"]),
                               simultaneous_phone=bool(phone["all_three_pairs"]),
                               moving_with_phone=bool(phone["needles"]["moving_with_phone"]))
    if "movie" in session:
        source = session["movie"]
        require(source["path"] == str(effective.get("phone_movie"))
                and (args.movie is None or args.movie == source["path"])
                and re.fullmatch(r"[a-f0-9]{64}", source["sha256"])
                and source["park_seconds"] >= 38, "Invalid movie session")
        park = {r["type"]: r for r in actions if r["type"].startswith("park.")}
        duration = park["park.end"]["host_us"] - park["park.start"]["host_us"]
        stopped = park["park.content"]["content"] != "video" and duration >= source["park_seconds"] * 1_000_000
        movie = phone.get("movie", {})
        result["movie_source"] = dict(source, observed_park_seconds=duration / 1e6,
                                      before_drive=park["park.content"]["content"])
        result["validated"]["stationary_movie"] = bool(stopped and movie.get("visible_motion")
            and movie["shared_sequences"] >= 2 and not movie["unconfirmed_stationary_source"]
            and not movie["unconfirmed_stationary_a1"])
    else:
        require(not args.movie and effective.get("phone_movie") in (None, "None", ""), "Missing movie configuration")
    print(json.dumps(result, indent=2))
    require(result["validated"].get("stationary_movie", True), "No verified moving movie while parked")
    require(phone["all_three_pairs"], "No same-source phone and road acknowledgements")
    require(phone["needles"]["moving_with_phone"], "No attributed phone frame with moving gauges")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("name")
    parser.add_argument("--target", choices=("cpu", "cpu-full", "cuda"), required=True)
    parser.add_argument("--seconds", type=int, help="Runner duration in seconds")
    parser.add_argument("--drive-seconds", type=int)
    parser.add_argument("--phone-hz", type=int, choices=(20, 30, 60))
    parser.add_argument("--renderer", choices=("serial", "parallel"), default="serial")
    parser.add_argument("--cluster-hz", type=float)
    parser.add_argument("--ultra-hz", type=float)
    pins = parser.add_mutually_exclusive_group()
    pins.add_argument("--pin-road", action="store_true", help="Run the CUDA road driver and browser on CPUs 12..23")
    pins.add_argument("--pin-clients", action="store_true", help="Run both pages and phone processes on CPUs 12..23")
    parser.add_argument("--movie", nargs="?", const=MOVIE, metavar="LAB_FILE",
                        help="Play a local clip under lab/ while parked, then drive. Defaults to the reference film")
    parser.add_argument("--park-seconds", type=int, help="Stationary phase with --movie, at least 38 seconds")
    parser.add_argument("--movie-fps", type=int, choices=(30, 60), help="Independent native rate for the central movie")
    parser.add_argument("--csi-ms", type=int, default=100, help="CSI publication period, 16..500 ms")
    parser.add_argument("--csi-pacing", choices=("fixed", "display"), default="fixed")
    parser.add_argument("--instrument-cadence-ms", type=int, choices=(20, 40, 100), default=100)
    parser.add_argument("--scene-divisor", type=int, choices=(1, 2, 3, 6), default=1,
                        help="Draw the synthetic 3D road every N animation frames while retaining all A1 paints")
    parser.add_argument("--road-publish-ms", type=int, choices=(25, 80), default=80)
    parser.add_argument("--runs", type=Path, help="Use a returned run archive with --verify")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Check the local build's property names without running it")
    action.add_argument("--execute", action="store_true", help="Launch the specified test inside this cell")
    action.add_argument("--verify", action="store_true", help="Read a complete local capture without launching a guest")
    args = parser.parse_args()
    require(not (args.pin_road or args.pin_clients) or args.target == "cuda", "Client pinning requires --target cuda")
    full = args.target == "cpu-full"
    if args.drive_seconds is None:
        args.drive_seconds = 82 if full and not args.movie else 52
    if args.phone_hz is None:
        args.phone_hz = 30 if full or args.movie else 20
    require(all(hz is None or 1 <= hz <= args.phone_hz for hz in (args.cluster_hz, args.ultra_hz)),
            "Secondary rates must be between 1 Hz and the phone rate")
    require(args.movie or args.park_seconds is None, "--park-seconds requires --movie")
    require(args.movie or args.movie_fps is None, "--movie-fps requires --movie")
    if args.movie is not None:
        require(args.movie.startswith("lab/") and ".." not in Path(args.movie).parts,
                "Use a relative movie path under lab/")
    if args.park_seconds is None:
        args.park_seconds = 38 if args.movie else 0
    require(not args.movie or args.park_seconds >= 38, "Movie playback requires at least 38 s in Park")
    if args.seconds is None:
        args.seconds = {"cuda": 115, "cpu": 150, "cpu-full": 187}[args.target]
        if args.movie:
            args.seconds += args.park_seconds + 22
    require(re.fullmatch(r"L\d{3,5}", args.name), "Use an L run name with 3 to 5 digits")
    require(args.verify or not args.runs, "--runs requires --verify")
    run = (args.runs or LINUX / "runs") / args.name
    if args.verify:
        verify(args, run)
        return
    require(40 <= args.drive_seconds <= args.seconds - 55 - args.park_seconds and args.seconds <= 14400,
            "Insufficient browser window")
    require(16 <= args.csi_ms <= 500, "CSI interval must be 16..500 ms")
    commands = plan(args, run)
    print(" ".join(f"{k}={v}" for k, v in surface(args).items()))
    for role, command in commands.items():
        print(role, shlex.join(command), flush=True)
    if args.execute:
        capture(args, run, commands)
    elif args.check:
        print(json.dumps(capabilities(args.target, args.instrument_cadence_ms)))
    else:
        print("Plan only. No processes started.")


if __name__ == "__main__":
    os.umask(0o077)
    sys.dont_write_bytecode = True
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f"Dual capture rejected: {error}")
