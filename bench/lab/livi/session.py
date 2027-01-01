"""Supervise the lab's own disposable LIVI session. Never operate on a container by name alone."""
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess as sp
import time

from .build import HERE, LAB, PAYLOAD, PROJECT, REV, RUNTIME, image_id, locked, require, verify_payload
from .drive_tail import MAX_ROAD_SECONDS

OWNER = hashlib.sha256(os.fsencode(LAB)).hexdigest()[:16]
NAME = "audi-lab-" + OWNER
RUNDIR = Path("/run/user") / str(os.getuid())
SESSIONS = LAB / "sessions"
CURRENT = SESSIONS / "current.json"
MODULES = ("engine.py", "inside.sh", "cluster.py", "windows.py", "vss.py", "sound.py", "wheel.py",
           "livi_client.py", "comfort.py", "scenarios.py", "monitor.py", "drive_tail.py", "road_live.py")


def video_cpus():
    """Preserve the measured CPU profile when possible, never exceed our own affinity."""
    allowed = os.sched_getaffinity(0)
    preferred = range(64, 72)
    return list(preferred) if set(preferred) <= allowed else sorted(allowed)[:8]


def encode(item):
    return json.dumps(item, allow_nan=False, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"


def file_json(path):
    return json.loads(path.read_bytes())


def identity():
    if not CURRENT.exists():
        return None
    row = file_json(CURRENT)
    require(re.fullmatch(r"[a-f0-9]{64}", row["id"]) and
            re.fullmatch(r"\d{8}T\d{12}Z", row["run"]), "Invalid session file")
    return row


def dirs(row):
    return RUNDIR / f"{NAME}-{row['run']}", SESSIONS / row["run"]


def inspect(row):
    if row is None:
        return False
    result = sp.run(["docker", "container", "inspect", "-f",
                     '{{.State.Running}} {{.Config.Image}} {{index .Config.Labels "audi.owner"}} '
                     '{{index .Config.Labels "audi.session"}}', row["id"]], text=True, capture_output=True, timeout=8)
    if result.returncode:
        require("No such" in result.stderr, "Docker daemon unavailable")
        return False
    values = result.stdout.split()
    require(values[1:] == [RUNTIME, OWNER, row["run"]], "Unrelated container, operation aborted")
    return values[0] == "true"


def ask(request, row=None, timeout=10):
    row = row or identity()
    require(row is not None, "No LIVI session")
    if row.get("road_manual") and request.get("op") in ("scenario", "drive", "status"):
        from . import driver
        require(re.fullmatch(r"L[0-9]{3,5}", row["road_run"]), "Invalid host driver")
        return driver.ask(request, row, LAB / "evidence" / row["road_run"], timeout=min(timeout, 1))
    packet = encode(dict(request, sent_ns=time.monotonic_ns()))
    require(len(packet) <= 4096, "Request too large")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(timeout)
        client.connect(str(dirs(row)[0] / "control.sock"))
        client.sendall(packet)
        with client.makefile("rb") as stream:
            reply = json.loads(stream.readline(16384))
    require(reply.get("ok"), f"Command failed · {reply.get('error', 'no response')}")
    return reply


def vehicle_state(row, live):
    state = file_json(live / "vehicle.json")
    if row.get("wayland_video"):
        state["parked_video"] = True
    if row.get("road_manual") and state.get("vehicle") and not state.get("closed"):
        require(state.get("road_run") == row["road_run"] and state.get("drive") == row["drive"],
                "Unrelated manual driving session")
        control = ask({"op": "status"}, row, .25)
        if control["fresh"]:
            state.update(host_control=True, scenario=control["scenario"],
                         scenario_id=control["scenario_id"], pedal_lease=control["armed"])
            panel = PROJECT / ".local-mmi/linux/runs" / row["road_run"] / "phone-panel.json"
            try:
                status = file_json(panel)
                if (status["run"] == row["road_run"] and status["source"] == "SIMULATED"
                        and status["connected"] is True and status["call"] in ("idle", "ringing", "active")
                        and 0 <= time.monotonic_ns() // 1000 - status["host_us"] <= 1_750_000):
                    state.update(sim_call=status["call"], cluster_content=status["content"])
            except (OSError, ValueError, TypeError, KeyError):
                pass
    return state


def status():
    row = identity()
    running = inspect(row)
    result = dict(active=running, source="SIMULATED", renderer="LIVI NATIVE", iphone=False, official_ultra=False)
    if row is None:
        return result
    live, directory = dirs(row)
    result.update(run=row["run"], evidence=str(directory))
    if row.get("wayland_video"):
        result["wayland_video"] = True
    if running:
        result.update(width=row["width"], recording=row["record"])
        if (live / "windows.json").exists():
            snap = file_json(live / "windows.json")
            result["windows"] = snap
            result["ready"] = (time.monotonic_ns() - snap["ns"] < 2_000_000_000 and
                               min(snap["main"], snap["cluster"]) > 0 and (live / "control.sock").is_socket())
        if (live / "vehicle.json").exists():
            result["state"] = vehicle_state(row, live)
        if (live / "audio.json").exists():
            result["audio"] = file_json(live / "audio.json")
    elif (directory / "data/exit.json").exists():
        result["exits"] = file_json(directory / "data/exit.json")
    return result


def stage(directory, *, wayland_video=False, view=False, call_focus=False):
    sources = directory / "code/lab"
    (sources / "livi").mkdir(mode=0o700, parents=True)
    (sources / "units").mkdir()
    for name in MODULES:
        shutil.copyfile(HERE / name, sources / "livi" / name)
    if call_focus:
        shutil.copyfile(HERE / "call_focus.py", sources / "livi/call_focus.py")
    if view:
        shutil.copyfile(HERE / "view_park.py", sources / "livi/view_park.py")
    if wayland_video:
        (sources / "livi/video").mkdir()
        for name in ("wayland.py", "video/movie.py", "video/observe.py", "video/session.py"):
            shutil.copyfile(HERE / name, sources / "livi" / name)
    for name in ("road_dynamics.py", "road_world.py", "dynamics.py", "propulsion.py", "vehicle.py",
                 "ecu.py", "units/__init__.py",
                 "units/core.py", "units/climate.py", "units/models.py"):
        shutil.copyfile(PROJECT / "lab" / name, sources / name)
    return {str(p.relative_to(sources)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(sources.rglob("*")) if p.is_file()}


def wait_for(row, seconds=38):
    live, evidence = dirs(row)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if (live / "windows.json").is_file() and (live / "vehicle.json").is_file() and (live / "control.sock").is_socket():
            snap = file_json(live / "windows.json")
            if snap["main"] and snap["cluster"]:
                result = ask({"op": "check"}, row)
                require(not result["different"], "VSS startup mismatch")
                return status()
        if (evidence / "data/exit.json").is_file() or not inspect(row):
            break
        time.sleep(.15)
    raise RuntimeError(f"LIVI failed to reach readiness. Check {evidence}")


def road_reserve(seconds, record):
    """Reserve room for A1, CSI, telemetry and optional two-window JPEG and PCM archives."""
    return 15 + max(0, (seconds - 1) // 600) * (9 if record else 3)


def start(width=1920, record=False, *, exclusive=False, a1_run=None, a1_cell=None, road=None,
          wayland_video=False, road_manual=False, shared_media=False, view_nonce=None, call_focus=False,
          road_seconds=600):
    require(type(road_seconds) is int and (road_seconds == 600 or
            (road_manual and 600 < road_seconds <= MAX_ROAD_SECONDS)), "Invalid road recording duration")
    require(not call_focus or shared_media, "Call focus needs shared media")
    if view_nonce is not None:
        require(exclusive and a1_run and a1_cell and record and width == (1920 if wayland_video else 1280)
                and road is None
                and re.fullmatch("[a-f0-9]{32}", view_nonce), "VIEW needs a new, exclusive A1 recording")
    require(not road_manual or (road and exclusive), "Expected an exclusive host driver")
    require(not shared_media or (road and exclusive), "Expected a paired drive for the music card")
    if wayland_video:
        require(width == 1920 and road is None
                and ((a1_run is None and a1_cell is None) or (a1_run and a1_cell and exclusive and record)),
                "Wayland video needs the 1920-wide parked simulator")
    with locked("session"):
        row = identity()
        if inspect(row):
            require(not exclusive and not a1_run and not road, "A session is already running. This test needs a free bench")
            require(width == row["width"] and (not record or row["record"])
                    and wayland_video == row.get("wayland_video", False),
                    "Session already active with different settings")
            return status()
        require(os.getuid() == 1000 and RUNDIR.is_dir(), "Expected uid 1000 with a private runtime directory")
        require(image_id(RUNTIME) == RUNTIME, "Missing runtime. Use audi-lab livi build --restore-images")
        verify_payload()
        require(width in (1280, 1920), "Unsupported width")
        if a1_run is not None:
            require(exclusive and width == (1920 if wayland_video else 1280) and re.fullmatch("L[0-9]{3,5}", a1_run)
                    and re.fullmatch("[A-Z][A-Z0-9]{1,11}", a1_cell or ""),
                    "A1 capture needs a dedicated stationary session")
            frames = RUNDIR / f"a3-livi-{a1_run}"
            require(not frames.is_symlink() and frames.is_dir() and not any(frames.iterdir()),
                    "Expected a new A1 capture directory")
        if road:
            owner, drive = road
            require(exclusive and not a1_run and re.fullmatch(r"L[0-9]{3,5}", owner)
                    and re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", drive), "Invalid drive identity")
            drive_dir = PROJECT / ".local-mmi/linux/runs" / owner / "drives" / drive
            log = drive_dir / "drive.jsonl"
            require(log.resolve(strict=True) == log and log.is_file(), "Expected an original local drive log")
            from .road_live import RoadLive
            with RoadLive(drive_dir.parents[2], owner, drive) as reader:
                require(reader.poll() and not reader.rejected, "No fresh state from the selected drive")
        # A guided tour runs for about 250 s, including the stationary film at the end.
        record_seconds = road_seconds if road else 120
        frame_budget = 60 * record_seconds if road or a1_run else 3600
        reserve = (road_reserve(record_seconds, True) if road else 5) if record else 1
        require(shutil.disk_usage(LAB).free >= reserve * 1024**3, "Insufficient disk space")
        row = dict(run=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"), width=width, record=record)
        if a1_run:
            row["a1_run"] = a1_run
            row["a1_cell"] = a1_cell
            if view_nonce is not None:
                from .view_park import binding
                row["view"] = binding(a1_cell, a1_run, row["run"], view_nonce)
        if road:
            row.update(road_run=owner, drive=drive)
            if road_manual:
                row["road_manual"] = True
            if shared_media:
                row["shared_media"] = True
            if call_focus:
                row["call_focus"] = True
        if wayland_video:
            row["wayland_video"] = True
        exchange, folder = dirs(row)
        folder.mkdir(parents=True, mode=0o700)
        exchange.mkdir(mode=0o700)
        report = dict(revision=REV, image=RUNTIME, source="SIMULATED", renderer="LIVI NATIVE",
                      frame_budget=frame_budget, audio_budget_s=record_seconds,
                      external_network=False, files=stage(folder, wayland_video=wayland_video, view="view" in row,
                                                         call_focus=call_focus))
        evidence = folder / "data"
        evidence.mkdir(mode=0o700)
        cpus = video_cpus() if wayland_video else None
        cmd = ["docker", "run", "--pull=never", "--rm", "--init", "-d", "--name", NAME,
               "--label", "audi.owner=" + OWNER, "--label", "audi.session=" + row["run"],
               "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
               "--pids-limit=384", "--memory=3800m" if wayland_video else "--memory=6g",
               f"--cpus={len(cpus) if cpus else 8}", "--shm-size=512m",
               "--tmpfs", "/tmp:rw,nosuid,nodev,size=1536m,mode=1777", "--user", "1000:1000",
               "-e", f"A3_WIDTH={width}", "-e", f"A3_RECORD={int(record)}",
               "-e", f"A3_FRAME_LIMIT={frame_budget}", "-e", f"A3_AUDIO_SECONDS={record_seconds}",
               "--workdir=/opt/bench"]
        if cpus:
            report["video_cpu_ids"] = cpus
            cmd.extend(["--ipc=private", "--memory-swap=3800m", "--cpuset-cpus=" + ",".join(map(str, cpus)),
                        "-e", "A3_WAYLAND_VIDEO=1"])
            late_frames = os.environ.get("A3_VIDEO_LATE_FRAME")
            if late_frames == "1" or (late_frames == "2" and exclusive and record and not a1_run):
                report["waylandsink_max_lateness_ns"] = 33_333_333 if late_frames == "1" else 66_666_667
                cmd.extend(["-e", f"A3_VIDEO_LATE_FRAME={late_frames}"])
        if a1_run:
            cmd.extend(["--mount", f"type=bind,src={frames},dst=/frames", "-e", "A3_ARCHIVE_SIMULATED=1"])
            if "view" in row:
                cmd.extend(["-e", "A3_VIEW_PARK=" + json.dumps(row["view"])])
        if road:
            cmd.extend(["--mount", f"type=bind,src={drive_dir},dst=/road/{owner}/drives/{drive},readonly",
                        "-e", "A3_ROAD_RUN=" + owner, "-e", "A3_ROAD_DRIVE=" + drive])
            if shared_media:
                cmd.extend(["-e", "A3_MUSIC_CARD=1"])
            if call_focus:
                from .call_focus import OWNER as focus_owner, binding
                with (drive_dir / focus_owner).open("xb") as marker:
                    marker.write(encode(binding(owner, drive, row["run"])))
                cmd.extend(["-e", "A3_CALL_FOCUS=" + row["run"]])
        for path, target, mode in ((PAYLOAD / "out", "/opt/native/out", "ro"),
                                   (PAYLOAD / "assets", "/opt/native/assets", "ro"),
                                   (folder / "code", "/opt/bench", "ro"), (exchange, "/exchange", "rw"),
                                   (evidence, "/evidence", "rw")):
            cmd.extend(["--mount", f"type=bind,src={path},dst={target}" + (",readonly" if mode == "ro" else "")])
        cmd += [RUNTIME, "bash", "/opt/bench/lab/livi/inside.sh"]
        row["id"] = sp.check_output(cmd, text=True, timeout=25).strip()
        require(re.fullmatch("[a-f0-9]{64}", row["id"]), "Invalid container id")
        (folder / "manifest.json").write_bytes(encode({**row, **report}))
        tmp = CURRENT.with_suffix(".tmp")
        tmp.write_bytes(encode(row))
        tmp.replace(CURRENT)
        try:
            return wait_for(row)
        except BaseException:
            if inspect(row):
                shutdown(row)
            elif exchange.is_dir():
                shutil.rmtree(exchange)
            raise


def shutdown(row):
    exchange, folder = dirs(row)
    sp.run(["docker", "stop", "-t", "24", row["id"]], check=True, stdout=sp.DEVNULL, timeout=34)
    require(not inspect(row), "The session is still running")
    if exchange.is_dir():
        shutil.rmtree(exchange)
    return folder


def stop(expected_run=None):
    with locked("session"):
        row = identity()
        if expected_run is not None:
            require(row is not None and row["run"] == expected_run, "Session changed")
        if inspect(row):
            shutdown(row)
        return status()
