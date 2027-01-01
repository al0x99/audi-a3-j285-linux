"""Run the simulated head unit beside one J285 run, in the place of the P3853."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from bench import LIVE, save


def video_outcome(output, live_bus):
    """Keep the original cluster verdict and the simulated film result separate."""
    events = json.loads((output / "video-events.json").read_bytes())
    video = json.loads((output / "video-player.json").read_bytes())
    intent = video["requested"]
    attempts = [e for e in events if e["name"] in ("context.wanted", "context.reselect")
                and e["context"] == 32]
    grant = any(e["name"] == "context.granted" and e["context"] == 32 for e in events)
    required = intent["context"] == 32 and intent["playback"]
    measured = live_bus and intent["marker"]
    matched = video["bus"]["matched"] if measured else None
    result = dict(source="SIMULATED", audio_granted=grant, requests=len(attempts), required=required,
                  sent=video["pictures"], marked_a1=matched, missed=sum(
                      e["name"] == "context.missing" for e in events))
    result["delivered"] = grant and video["pictures"] >= 2
    result["visible"] = result["delivered"] and matched >= 2 if measured else None
    return result


class NoInput:
    """The head unit process writes the CSI files itself. K28 only needs the interface."""

    error = None

    def __init__(self, *_args, **_kwargs):
        pass

    start = tick = close = lambda self: None


def stop(process, sig=signal.SIGTERM):
    if not process or process.poll() is not None:
        return
    process.send_signal(sig)
    try:
        process.wait(8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def partner(scenario, output, player=None, *, road=False, live_bus=False, movie=None, publish_ms=80):
    here = Path(__file__).parent
    pinned = road and live_bus and os.environ.get("A3_PIN_CLIENTS") == "1"
    prefix = ["taskset", "--cpu-list", "12-23"] if pinned else []
    if player is not None:
        command = [str(here.with_name("video") / "service.py"), *player]
        source = "video player"
    else:
        command = [str(here / "head_unit.py"), "--scenario", scenario]
        if road:
            command.append("--road")
        if live_bus:
            command.append("--live-bus")
        if movie:
            command.extend(["--movie", str(movie.resolve(strict=True))])
        source = "phone head unit"

    @contextmanager
    def run(root, *, live, media, viewer):
        with (output / "head-unit.log").open("wb") as log:
            # The paired board reporter reads the peer's log from the run directory.
            log.write(f"SIMULATED {source}, no P3853 executable running\n".encode())
            log.flush()
            (root / "mmi.log").symlink_to(output / "head-unit.log")
            process = controller = None
            try:
                if road:
                    controller = subprocess.Popen(
                        [*prefix, sys.executable, "-B", here.with_name("road.py"), "--data-dir", output / "drives",
                         "--publish-ms", str(publish_ms), "--live", LIVE, *(["--live-bus"] if live_bus else [])],
                        stdout=log, stderr=subprocess.STDOUT)
                process = subprocess.Popen([*prefix, sys.executable, "-B", *command, "--root", str(root),
                                            "--output", str(output), "--live", str(LIVE)],
                                           stdout=log, stderr=subprocess.STDOUT)
                limit = time.monotonic() + 20
                while not (root / "fpk.sock").is_socket():
                    if (process.poll() is not None or controller and controller.poll() is not None
                            or time.monotonic() > limit):
                        raise RuntimeError("The simulated head unit did not start, see head-unit.log")
                    time.sleep(.05)
                if pinned:
                    save(output / "client-affinity.json",
                         {"head_unit": sorted(os.sched_getaffinity(process.pid)),
                          "road": sorted(os.sched_getaffinity(controller.pid))})
                yield process
                if controller and controller.poll() is not None:
                    raise RuntimeError("Road server exited early, see head-unit.log")
            finally:
                stop(controller, signal.SIGINT)
                stop(process)
        if process.returncode:
            raise RuntimeError(f"Simulated {source} exited with {process.returncode}, see head-unit.log")
    return run
