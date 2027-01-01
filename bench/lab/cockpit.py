#!/usr/bin/env python3
"""Start the P3853 lab and feed the J285's Audio window from the local desktop."""
import argparse
import asyncio
from bisect import bisect_right
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

LAB = Path(__file__).resolve().parent
PYTHON = LAB.parent / ".local-mmi/linux/venv/bin/python"
CHECKPOINT = LAB.parents[1] / "audi-a3-cells/_shared/mmi-snapshot/S02"
ROAD_MOVIE = LAB.parent / ".local-mmi/linux/qa/projection/strada/strada.mkv"
TOUR = ("2:content=video,54:content=map,82:act=call,91:act=answer,107:act=hangup,"
        "117:content=music,132:act=next,146:content=map,214:content=video,247:content=instruments")
if __name__ == "__main__" and Path(sys.executable) != PYTHON:
    if not PYTHON.is_file():
        sys.exit(f"Missing lab environment: {PYTHON}")
    os.execv(PYTHON, [str(PYTHON), "-Bu", __file__, *sys.argv[1:]])

from bench import LINUX, LIVE, RUNS, save
import browser
import menus
import mmi_j285_viewer as viewer
import playback
import projection
import sync

BASE_FLAGS = ("--objective full --ipu-clock --observer full --app-trace --manager-trace "
              "--confirm-plane --gpu-experiment simd-use --scan-store tmpfs --scan-poll-ms 2 --italian "
              "--clock --settings-ms 1000 --a1-compression 1").split()
FLAGS = [*BASE_FLAGS, "--projection"]


def await_driver(run, process, *, native=False):
    deadline = time.monotonic() + 870
    while time.monotonic() < deadline:
        if process and process.poll() is not None:
            raise RuntimeError(f"Launcher exited with {process.returncode} before the display started")
        try:
            status = browser.load(RUNS / run / "browser.json")
            if status["run"] != run or not status["running"]:
                raise RuntimeError("Need a new paired run")
            if native:
                if status.get("projection") or status["source"] != "P3853 BrowserFpk":
                    raise RuntimeError("Need original BrowserFpk without projection")
            elif not status.get("projection"):
                raise RuntimeError("Need a new paired run with --projection")
            if status.get("driver") and status.get("available"):
                return status["instance"] if native else projection.session(run)
        except FileNotFoundError:
            pass
        time.sleep(.25)
    raise TimeoutError("Timed out waiting for BrowserFpk")


def returning(history, row, stamp):
    """A retained media focus may let us retry. It never counts as a paired BC control."""
    if (sync.valid_sample(row) and row["ready"] and sync.unsigned(row.get("host_us"))
            and 0 <= stamp - row["host_us"] < menus.FRESH_US
            and all(row[s]["ack"] and row[s]["sync"] and row[s]["beats"] >= 3 for s in sync.SIDES)):
        mmi, cluster = row["P3853"]["display"], row["J285"]["display"]
        if (mmi["state"] == cluster["state"] == 3 and mmi["context"] == 176
                and mmi["focus"] == 8 and cluster["context"] == 177 and cluster["focus"] == 1):
            return menus.counters_advanced(history, row, stamp)
    history.clear()
    return False


def prepare(run, instance, latch):
    owner = browser.load(LINUX / "active.json")
    root = Path(owner["root"])
    if owner["run"] != run or projection.session(run) != instance:
        raise RuntimeError("The selected run changed")

    def note(event, **details):
        record = {"host_us": browser.now(), "event": event, **details}
        print(f"{run} {event}", details, flush=True)
        log.write(json.dumps(record) + "\n")

    async def select_usb():
        """Only select the USB source. Leave track choice to the user."""
        from mmi_telemetry import guest

        def check():
            if not browser.belongs(root, owner) or projection.session(run) != instance:
                raise RuntimeError("The paired USB session changed")

        @asynccontextmanager
        async def channel():
            check()
            async with guest(root / "r.sock", "http://localhost:3857") as ws:
                check()
                yield ws
            check()

        class Selection(viewer.MMIPlayer):
            async def request(self, service, path, command="retrieve", body=None):
                try:
                    return await super().request(service, path, command, body)
                except TimeoutError:
                    note("media.timeout", service=service, path=path, command=command)
                    check()
                    if command == "retrieve":
                        return await super().request(service, path, command, body)
                    # The target can become active after the RUDI response deadline.
                    # Continue the source readback loop without repeating the write.
                    if service != "/entertainmentcontrol" or command != "update":
                        raise

        async with asyncio.timeout(35):
            await Selection(channel).select_source("MEDIA", "USB")

    def wait_for(menu, limit):
        history, retained = [], []
        start = time.monotonic()
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if not browser.belongs(root, owner):
                raise RuntimeError("The runner stopped")
            row = browser.load(root / "fpk.json")
            status = browser.load(root.parent / "browser.json")
            now = browser.now()
            paired = menus.advancing(history, row, menu, now)
            retry_only = menu == "BC" and returning(retained, row, now)
            screen = status.get("screen") or ""
            if (status["instance"] == instance and 0 <= now - status["observed_us"] < menus.FRESH_US
                    and status.get("active") == menu and not status.get("menu_waiting")
                    and ("FPK_PLAYER" in screen if menu == "Audio" else screen == "Screen: KOMBI_NATIVE")):
                if paired:
                    note("context.confirmed", menu=menu, sample=row, screen=screen)
                    return True
                if retry_only and time.monotonic() - start >= 18:
                    note("context.return_only", menu=menu, sample=row, screen=screen)
                    return True
            time.sleep(.15)
        note("context.timeout", menu=menu, sample=row, screen=status.get("screen"))
        return False

    with browser.controls(), (root.parent / "cockpit.jsonl").open("x", buffering=1) as log:
        note("session.start", run=run, instance=instance, source="HYBRID")
        def read_usb(limit, *, paused=False):
            deadline = time.monotonic() + limit
            while True:
                if not browser.belongs(root, owner):
                    raise RuntimeError("The runner stopped during USB selection")
                usb = playback.current(root, run)
                if usb["available"] and (not paused or usb["state"] == "PAUSED"):
                    return usb
                if time.monotonic() >= deadline:
                    return usb
                time.sleep(1)

        usb = read_usb(3)
        if not usb["available"]:
            try:
                asyncio.run(select_usb())
            except TimeoutError:
                note("media.unconfirmed", action="usb")
            usb = read_usb(25)
        if usb.get("state") == "PLAYING":
            try:
                asyncio.run(viewer.paired_player(LIVE, instance, "pause", None))
            except RuntimeError as error:
                note("media.unconfirmed", action="pause", error=str(error))
            usb = read_usb(18, paused=True)
        note("media.readback", usb=usb)
        if not usb["available"] or usb["state"] != "PAUSED":
            raise RuntimeError("No verified paused USB source on P3853")
        menus.run(argparse.Namespace(run=run, wait=215, dwell=18, enter_after_latch=latch,
                                     cycles=1, align_beat=True, reacquire_home=True))
        if not wait_for("Audio", 28):
            # A request ACK can precede a fresh J285 ID 2 or leave it on 0xb1.
            # Report it as a failed selection and make one explicit return to BC.
            note("context.return", requested_us=browser.select(owner, instance, "BC"))
            if not wait_for("BC", 30):
                raise RuntimeError("The cluster did not return to BC")
            note("context.reselect", requested_us=browser.select(owner, instance, "Audio"))
            if not wait_for("Audio", 30):
                raise RuntimeError("No matching J285 and P3853 player context")
        note("session.ready", transport=browser.driver(root, run, instance).get("transport"))


def stop(process):
    if not process or process.poll() is not None:
        return
    process.send_signal(signal.SIGINT if str(LAB / "road.py") in map(str, process.args) else signal.SIGTERM)
    try:
        # lab/start may still collect evidence for 120 s and stop three clients (15 s each).
        process.wait(180 if str(LAB / "start") in map(str, process.args) else 40)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def new_run():
    for number in range(86000, 90000):
        run = f"L{number}"
        if not any(path.exists() for path in (RUNS / run, LINUX / f"{run}.start.jsonl", LINUX / "p" / f"A{number}")):
            return run
    raise RuntimeError("No unused demo run number")


def tour_closed(tour):
    browsers = tour.get("browsers")
    if (tour.get("incomplete") is not False or not isinstance(browsers, dict)
            or browsers.keys() != {"road_driver.py", "shots.py"}):
        return False
    statuses = [tour.get(key) for key in ("launcher", "phone", "road")]
    return all(type(code) is int and code == 0 for code in (*statuses, *browsers.values()))


def tour_checks(root, report, road, streams):
    """Keep emulator, road, phone and browser evidence on the same host clock."""
    from rtx.join import read
    tour = read(root / "tour.json")
    events = read(root / "phone/phone-events.json")
    actions = [e for e in events if e["name"] == "command"]
    calls = [e for e in events if e["name"].startswith("call.")]
    requested = [e for e in actions if e["value"] in ("call", "answer", "hangup")]
    transitions = [e["name"] for e in calls] == ["call.ringing", "call.active", "call.idle"]
    in_order = (transitions and [e["value"] for e in requested] == ["call", "answer", "hangup"]
                and all(a["us"] <= e["us"] < b["us"] for a, e, b in
                        zip(requested, calls, requested[1:] + [events[-1]])))
    raw = root / "drives" / road["drive"] / "drive.jsonl"
    with raw.open() as stream:
        states = [r for line in stream if (r := json.loads(line))["type"] == "state"]
    times = [r["host_us"] for r in states]

    def stationary(stamp):
        i = bisect_right(times, stamp) - 1
        if i < 0 or stamp - times[i] > 500_000:
            return False
        state = states[i]
        return (state["car"]["selector"] in ("P", "N") and state["car"]["speed_kmh"] == 0
                and state["inputs"]["brake"] >= .1)

    video = [s for s in report["samples"] if s["kind"] == "video" and s["verified"]]
    stopped = [s for s in video if stationary(s["source_host_us"])
               and stationary(report["origin_us"] + s["a1"]["published_us"])
               and (s["last_spi_ack_before_latch"] or {}).get("speed_kmh") == 0]
    rpm = [s["needles"]["rpm"]["reading"] for s in stopped if s["needles"].get("rpm")]
    pages = streams["browser"]["verified_only"] if streams is not None else {}
    pairs = {k: v["simultaneous_source_to_a1_ack"]["count"] for k, v in pages.items()}
    controls = road["controls"]
    probe = read(root / "road-proof/report.json")
    recording = report.get("movie", {})
    movie_source = report.get("movie_source", {})
    checks = dict(
        processes=tour_closed(tour),
        session=tour["run"] == root.name == report["run"] == probe["run"] == road["run"]
                and report["session"]["bound"] and report["session"]["instance"] == tour["instance"],
        k28=all(report["reported"].get(f"k28_{stage}") is True for stage in ("capture", "composite", "rendering")),
        supervisor=not read(root / "exceptions.json") and "Requesting reset" not in (root / "console").read_text(errors="replace"),
        source=movie_source.get("verified") is True and movie_source["distinct_pictures"] >= 2,
        pixels=report["passed"] and report["exact_rgb"] == report["verified_changes"] and not report["issues"],
        recording=recording.get("omitted_publications") == 0 and not recording.get("plane_only_frames"),
        instruments=bool(rpm) and max(rpm) - min(rpm) > 60,
        parked=len(stopped) == len(video) > 1,
        road=probe["complete"] and probe["frame_count"] == road["browser"]["n"]
             and any(s["car"]["speed_kmh"] > 5 for s in states),
        commands=controls["requests"] > 0 and not controls["unmatched"],
        paired_displays=all(pairs.get(k, 0) >= 2 for k in ("navigation", "phone", "video")),
        scripted_call=in_order)
    issues = list(report["issues"])
    unverified = [s for s in report["samples"] if not s["verified"]]
    if unverified:
        repeats = sum(s["previous_pixels"]["different_pixels"] == 0 for s in unverified)
        issues.append(f"{len(unverified)} unverified candidates, including {repeats} unchanged player windows")
    if recording.get("omitted_publications"):
        issues.append(f"{recording['omitted_publications']} publications without complete latch evidence")
    if streams is None:
        issues.append("Paired receipts unavailable without a complete projection proof")
    return dict(run=root.name, passed=all(checks.values()), checks=checks, issues=issues,
                scope="Hybrid P3853 and J285 tour with simulated content. Browser receipts exclude physical scanout.",
                cuda_gpu=road["cuda_gpu"], video_frames=len(video), confirmed_parked=len(stopped),
                rpm_range=[min(rpm), max(rpm)] if rpm else None, paired_receipts=pairs,
                exact_rgb=report["exact_rgb"], candidates=len(report["samples"]),
                verified_changes=report["verified_changes"], recording_sha256=recording.get("sha256"),
                road_browser=road["browser"], controls=controls, display_timing=pages)


def verify_tour(root, dest, movie, require_rtx, geometry_reference=None):
    import projection_proof
    from phone.measure import measure
    from rtx.join import join, read
    root = root.resolve(strict=True)
    drive = read(root / "road-proof/report.json")["drive"]
    if not re.fullmatch(r"\d{8}T\d{12}Z", drive) or dest.exists() or dest.resolve().is_relative_to(root):
        raise ValueError("Expected a complete drive and a new output directory outside the run")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        out = Path(temp) / "evidence"
        out.mkdir()
        road = join(root, root / "drives" / drive, require_rtx=require_rtx)
        save(out / "drive.json", road)
        try:
            report = projection_proof.analyze(root, out, projection="all", movie_source=movie,
                                              geometry_reference=geometry_reference)
        except ValueError as exc:
            # Keep the independent drive measurement. Never publish unverified images.
            summary = dict(run=root.name, passed=False, status="invalid", issues=[str(exc)])
            rejected = Path(temp) / "rejected"
            out.rename(rejected)
            out.mkdir()
            (rejected / "drive.json").rename(out / "drive.json")
        else:
            save(out / "report.json", report)
            streams = None
            if report["passed"]:
                streams = measure(root / "phone/phone-streams.csv", proof=out / "report.json")
                save(out / "displays.json", streams)
            summary = tour_checks(root, report, road, streams)
        save(out / "verification.json", summary)
        out.rename(dest)
    print(dest / "verification.json", summary.get("checks", {}), summary["issues"], flush=True)
    return int(not summary["passed"])


def navi_owner(run, launcher_pid, owner, records):
    first = records[0]
    children = {r["role"]: r["pid"] for r in records if r["event"] == "spawn" and r["owned"]}
    if (first["event"] != "launcher_start" or first["pid"] != launcher_pid
            or first["boot"] != "A" + run[1:] or first["attach"] or first["projection"]
            or owner["run"] != run or owner["pid"] != children.get("runner")
            or not {"viewer", "arm", "browser"} <= children.keys()
            or any(r["run"] != run or r["event"] in ("reuse", "child_exit", "launcher_exit")
                   for r in records)):
        raise RuntimeError("New local P3853 lab ownership could not be established")


def navigation(argv):
    """Plan a single native Navi request. Only --execute starts a new lab."""
    parser = argparse.ArgumentParser(prog="cockpit.py navi", description=navigation.__doc__, allow_abbrev=False)
    parser.add_argument("run", help="Unused L-number with 3 to 5 digits")
    boot = parser.add_mutually_exclusive_group(required=True)
    boot.add_argument("--snapshot", type=Path, help="Local original, unpaired S02 checkpoint")
    boot.add_argument("--cold", action="store_true", help="New original ARM boot")
    parser.add_argument("--manual", action="store_true", help="Release the panel after the BC control, no click")
    parser.add_argument("--execute", action="store_true", help="Run the plan on an idle, isolated lab")
    args = parser.parse_args(argv)
    run = args.run
    if not re.fullmatch(r"L[0-9]{3,5}", run):
        parser.error("Choose a new L-number with 3 to 5 digits")
    command = [str(LAB / "start"), run, "--fresh-viewer", "--runtime", "original", "--mmi-equipment", "all",
               "--duration", "240", "--cpu", "default", "--capture-ms", "100", "--clock-divisor", "2",
               *BASE_FLAGS]
    if args.snapshot:
        command.extend(["--snapshot", str(args.snapshot.absolute())])
    request = argparse.Namespace(run=run, select="Navi", wait=215, dwell=18, cycles=1, align_beat=True,
                                 enter_after_latch=155, reacquire_home=True, manual=args.manual)
    if not args.execute:
        print(json.dumps(dict(command=command, control=vars(request), automatic_requests=int(not args.manual),
                              outcome="plan_only"), indent=2))
        return 0
    os.umask(0o077)
    journal = LINUX / f"{run}.start.jsonl"
    for path in (LINUX / "active.json", RUNS / run, journal, LINUX / "p" / ("A" + run[1:])):
        if os.path.lexists(path):
            raise FileExistsError(f"An idle lab and a new run are required: {path}")
    launcher = None
    try:
        with browser.controls():
            launcher = subprocess.Popen(command, cwd=LAB.parent)
            instance = await_driver(run, launcher, native=True)
            owner = browser.load(LINUX / "active.json")
            navi_owner(run, launcher.pid, owner, [json.loads(line) for line in journal.read_bytes().splitlines()])
            if (launcher.poll() is not None or not browser.belongs(Path(owner["root"]), owner)
                    or viewer.mmi_instance(Path(owner["root"])) != instance):
                raise RuntimeError("The new lab changed before the control")
            menus.run(request)
            if not args.manual:
                return launcher.wait()
        print(f"{run} BC control saved. Select Navigazione once in the local Live panel.", flush=True)
        return launcher.wait()
    finally:
        if launcher is not None and launcher.poll() is None:
            launcher.terminate()
            launcher.wait()


def main():
    if sys.argv[1:2] == ["navi"]:
        return navigation(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     epilog="For one original Navi selection, see cockpit.py navi --help")
    parser.add_argument("run", nargs="?", help="New L-number, assigned automatically for --demo")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--demo", action="store_true", help="Open the interactive road and a local film while parked")
    modes.add_argument("--tour", action="store_true", help="Record a hands-free browser drive and multimedia tour")
    modes.add_argument("--verify", action="store_true", help="Check a closed tour and export its A1 recording offline")
    parser.add_argument("--out", type=Path, help="New evidence directory for --verify or after --tour")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--attach", help="Reuse a running ARM boot and leave it open")
    source.add_argument("--join", action="store_true", help="Use an already running lab/start --projection")
    source.add_argument("--snapshot", type=Path, help="Path to the local unpaired S02 checkpoint")
    source.add_argument("--cold", action="store_true", help="Require a fresh P3853 boot even for --demo")
    parser.add_argument("--duration", default=600, type=int)
    parser.add_argument("--latch", type=int, default=220, help="First possible control latch on BC")
    parser.add_argument("--mmi-equipment", choices=("audio", "all"),
                        help="Select simulated L4C equipment for a new cluster, leaving P3853 unchanged")
    parser.add_argument("--prepare-only", action="store_true", help="Stop after confirming both UARTs with --join")
    parser.add_argument("--movie", type=Path, help="Local clip for the parked lab")
    parser.add_argument("--central-30", action="store_true",
                        help="Offer each fresh 30 Hz film frame to the paired central browser while parked")
    parser.add_argument("--geometry-reference", type=Path,
                        help="CPU run with matching projection and viewport for --rtx verification")
    parser.add_argument("--scenario", default="", help="Optional timed commands for the simulated phone")
    parser.add_argument("--road", action="store_true", help="Use the interactive road page for the instruments")
    parser.add_argument("--records", action="store_true", help="Send additional simulated road signals to J285")
    parser.add_argument("--rcs-thread", action="store_true", help="Run the separate Gen9 worker on the dev build")
    parser.add_argument("--rtx", action="store_true", help="Run the paired P3853 bench with the offline CUDA kit")
    parser.add_argument("--pin-clients", action="store_true", help="Use the isolated client CPU layout")
    parser.add_argument("--cpu", choices=["default", "Denverton-v2"], default="default")
    parser.add_argument("--clock-divisor", type=int, choices=[1, 2, 4], default=2)
    parser.add_argument("--capture-ms", type=int, choices=[16, 33, 50, 100], default=100)
    parser.add_argument("--uart-delay-ms", type=int, default=0,
                        help="Delay only the first connection to the P3853 virtual UART")
    parser.add_argument("--min-warmup", type=int, default=0, metavar="SECONDS",
                        help="Minimum P3853 age before starting a new J285")
    args = parser.parse_args()
    os.umask(0o077)
    if args.out and (not (args.verify or args.tour) or args.out.exists()):
        parser.error("--out requires --verify or --tour and a new directory")
    if args.geometry_reference and not (args.rtx and (args.verify or (args.tour and args.out))):
        parser.error("--geometry-reference requires --rtx and either --verify or --tour --out")
    if args.pin_clients and (not args.rtx or args.verify or args.attach):
        parser.error("--pin-clients needs --rtx with a new P3853")
    if args.mmi_equipment and (args.verify or args.join):
        parser.error("--mmi-equipment requires a new cluster")
    if args.records and (args.verify or args.join or args.rtx or args.rcs_thread
                         or not (args.demo or args.tour or args.road)):
        parser.error("--records requires a new --demo, --tour or --road without --rtx or --rcs-thread")
    if args.uart_delay_ms and (args.verify or args.join or not 1 <= args.uart_delay_ms <= 90000):
        parser.error("--uart-delay-ms requires a new session and a delay between 1 and 90000")
    if args.min_warmup and (args.verify or args.join or not 1 <= args.min_warmup <= 570):
        parser.error("--min-warmup needs a new session and a duration between 1 and 570 seconds")
    if args.central_30 and (args.verify or args.prepare_only or args.join
                            or not (args.demo or args.tour or (args.road and args.movie))):
        parser.error("--central-30 requires a new paired road and movie session")
    if args.verify:
        if not args.run or args.join or args.prepare_only or args.cold or args.attach or args.snapshot:
            parser.error("--verify needs a closed L-number or run directory")
        root = RUNS / args.run if re.fullmatch(r"L[0-9]{3,5}", args.run) else Path(args.run)
        movie = args.movie or (ROAD_MOVIE if ROAD_MOVIE.is_file() else LAB / "nav/source.mkv")
        dest = args.out or LINUX / "qa/projection" / (root.name + "-tour")
        return verify_tour(root, dest, movie.resolve(strict=True), args.rtx, args.geometry_reference)
    if args.rtx:
        if args.join or args.prepare_only:
            parser.error("--rtx must start a new J285")
        if not (args.attach or args.cold or args.snapshot) and os.environ.get("A3_DATA"):
            args.snapshot = Path(os.environ["A3_DATA"]) / "mmisnapshot/current"
        args.rcs_thread = True
    if args.tour:
        if args.scenario or args.duration < 415:
            parser.error("--tour needs its own timed scenario and a duration of at least 415 seconds")
        args.scenario = TOUR
    if args.demo or args.tour:
        if args.prepare_only or args.join:
            parser.error("--demo and --tour start a new session")
        args.run = args.run or new_run()
        if not (args.attach or args.cold or args.snapshot) and CHECKPOINT.exists():
            args.snapshot = CHECKPOINT
        args.road = True
        args.movie = args.movie or (ROAD_MOVIE if ROAD_MOVIE.is_file() else LAB / "nav/source.mkv")
        args.scenario = args.scenario or "2:content=video"
    if (not re.fullmatch(r"L[0-9]{3,5}", args.run or "") or args.latch < 0
            or args.prepare_only and not args.join or args.movie and not args.movie.is_file()):
        parser.error("Use a new L-number, a local movie and --join for preparation only")
    if args.rtx:
        from rtx.adapter import cuda_environment
        image = cuda_environment(os.environ, LAB.parent, args.movie)
    print(f"{args.run} · {RUNS / args.run}", flush=True)
    launcher = desk = road = None
    drivers = []
    try:
        if not args.join:
            target = ["--attach", args.attach] if args.attach else ["--runtime", "original"]
            if args.snapshot:
                print(f"P3853 · S02 · {args.snapshot}", flush=True)
                target += ["--snapshot", args.snapshot.resolve(strict=True)]
            flags = [*FLAGS, "--cpu", args.cpu, "--capture-ms", str(args.capture_ms),
                     "--clock-divisor", str(args.clock_divisor)]
            if args.records:
                flags.append("--records")
            if args.rcs_thread:
                flags.append("--rcs-thread")
            if args.rtx:
                flags.extend(["--rtx-image", image])
            if args.pin_clients:
                flags.append("--pin-clients")
            if args.mmi_equipment:
                flags.extend(["--mmi-equipment", args.mmi_equipment])
            if args.uart_delay_ms:
                flags.extend(["--uart-delay-ms", str(args.uart_delay_ms)])
            if args.min_warmup:
                flags.extend(["--min-warmup", str(args.min_warmup)])
            launcher = subprocess.Popen([LAB / "start", args.run, *target,
                                         "--duration", str(args.duration), *flags])
        instance = await_driver(args.run, launcher)
        if args.pin_clients:
            os.sched_setaffinity(0, range(12, 24))
            save(RUNS / args.run / "cockpit-affinity.json", dict(cpus=sorted(os.sched_getaffinity(0))))
        prepare(args.run, instance, args.latch)
        if args.prepare_only:
            return 0
        output = RUNS / args.run
        options = ["--movie", args.movie.resolve()] if args.movie else []
        if args.road:
            road = subprocess.Popen([sys.executable, "-B", LAB / "road.py", "--publish-ms", "80",
                                     "--data-dir", output / "drives"])
            options.append("--road")
        desk = subprocess.Popen([sys.executable, "-Bu", LAB / "phone/head_unit.py", "--project-run", args.run,
                                 "--output", output / "phone", "--scenario", args.scenario, *options],
                                env=dict(os.environ, A3_PAIRED_MOVIE_NATIVE=str(int(args.central_30))))
        print("Cockpit  http://127.0.0.1:3858/", flush=True)
        if road:
            print("Guida    http://127.0.0.1:3861/", flush=True)
        if args.tour:
            drivers.append(subprocess.Popen([
                sys.executable, "-Bu", LAB / "phone/shots.py", "http://127.0.0.1:3858/",
                output / "desk-1440", "--wait", "65", "--native", "--size", "1440x955",
                "4", "13", "27", "42", "57", "73", "85", "97", "111", "121", "138", "149",
                "180", "203", "227", "241", "253"]))
            drivers.append(subprocess.Popen([
                sys.executable, "-Bu", LAB / "road_driver.py", output / "road-proof", "--run", args.run,
                "--seconds", "82", "--no-wheel", "--quality", "0.6", "--every", "6",
                "--data-dir", output / "drives", "--park-seconds", "58", "--phone-dir", output, "--return-video"]))
        failed = set()
        while viewer.mmi_instance(LIVE) == instance:
            if any(p and p.poll() is not None for p in (road, desk, launcher)):
                raise RuntimeError("A lab process stopped early")
            for driver in drivers:
                if driver not in failed and driver.poll() not in (0, None):
                    failed.add(driver)
                    print(f"{Path(driver.args[2]).name} exited with {driver.returncode}. "
                          "Saving the remaining cluster observations.", file=sys.stderr, flush=True)
            time.sleep(.2)
        incomplete = any(driver.poll() != 0 for driver in drivers)
        stop(desk)
        stop(road)
        code = launcher.wait() if launcher else 0
        if args.tour:
            tour = dict(run=args.run, instance=instance, scenario=args.scenario,
                 launcher=code, phone=desk.returncode, road=road.returncode, incomplete=incomplete,
                 browsers={Path(driver.args[2]).name: driver.returncode for driver in drivers})
            save(output / "tour.json", tour)
            if not tour_closed(tour) and not code:
                raise RuntimeError("Tour incomplete. Check tour.json and the browser logs")
            if args.out:
                verification = verify_tour(output, args.out, args.movie.resolve(strict=True),
                                           args.rtx, args.geometry_reference)
                return code or verification
        return code
    finally:
        for process in (*drivers, desk, road, launcher):
            stop(process)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
