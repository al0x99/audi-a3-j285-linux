"""Parked local video using the staged LIVI video helpers and the live lab transport."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import time

import numpy as np
from PIL import Image
import movie
import observe

from . import cluster
from .cluster import require
import lab.livi.video.session as helper


def launch(processes, spawn, core):
    # The helper's diagnostic journal uses a different schema. Keep it in tmpfs.
    helper.OUT = Path("/tmp")
    helper.PROCS = processes
    weston = helper.prepare_weston()
    env = os.environ.copy()
    env.pop("DISPLAY")
    env.update(XDG_SESSION_TYPE="wayland", LIVI_COMPOSITOR_BACKEND="wayland")
    late_frames = env.pop("A3_VIDEO_LATE_FRAME", None)
    if late_frames in ("1", "2"):
        max_lateness_ns = round(int(late_frames) * 1_000_000_000 / movie.FPS)
        env["LIVI_GST_SINK"] = f"videoconvert n-threads=0 ! waylandsink max-lateness={max_lateness_ns}"
    spawn("core", core, env=env)
    ui = helper.wait_for(lambda: helper.pid_for("LIVI"), "Missing LIVI UI")
    _, _, wid, views = helper.arrange(ui)
    return dict(ui=ui, weston=weston, x11_weston=wid, wayland=views)


def verify_scene(scene):
    # Subprocesses and /proc only. The Xlib connection stays on the capture thread.
    started = time.monotonic_ns()
    wid, views = scene["x11_weston"], scene["wayland"]
    require(helper.geometry(wid) == [0, 0, 3440, 960]
            and helper.pid_for("LIVI") == scene["ui"] and helper.full_views() == views,
            "Weston window or LIVI surfaces changed")
    a, b = views["LIVI"], views["Cluster"]
    require(a["surface"] != b["surface"] and a["y"] == b["y"] and 0 <= a["y"] <= 960-752
            and 0 <= a["x"] <= b["x"]-1280 and b["x"]+1920 <= 3440, "Invalid LIVI layout")
    return started


def verify_owner(display, scene):
    require(cluster.window_owner(display, scene["x11_weston"]) == scene["weston"],
            "Weston X11 owner changed")


def verify(display, scene):
    verify_owner(display, scene)
    return verify_scene(scene)


def touch(scene, x, y):
    with cluster.private_display() as display:
        verify(display, scene)
        view = scene["wayland"]["LIVI"]
        helper.point(view["x"]+x, view["y"]+observe.TITLE+y)
        helper.command("xdotool", "click", "1")
    return dict(x=x, y=y, target="main", delivered_to="Weston", applied=None)


def changed(canvas, views, stamp, previous):
    """Compare every visible pixel. Keep owned, immutable crops beyond the next XShm read."""
    for name, view in (("main", views["LIVI"]), ("cluster", views["Cluster"])):
        left = view["x"] - views["LIVI"]["x"]
        crop = canvas[observe.TITLE:, left:left+view["width"]]
        # shared_image validates the little-endian 32-bit BGRX visual. Ignore the X byte.
        words = np.bitwise_or(crop.view("<u4"), np.uint32(0xff000000), order="C")
        if name in previous and np.array_equal(previous[name], words):
            continue
        words.flags.writeable = False
        previous[name] = words
        pixels = words.view(np.uint8)
        meta = dict(capture="weston", surface=view["surface"])
        if name == "main":
            meta["video_id"] = movie.marker(pixels)[0]
        yield name, view["width"], stamp, pixels, meta


def fresh_scene(checked, renewal, now):
    """Only a successful check can extend the deadline. The caller never waits for a check."""
    if renewal is not None and renewal.done():
        checked = renewal.result()
        renewal = None
    require(now - checked < 500_000_000, "Weston identity verification expired")
    return checked, renewal


@contextmanager
def main_bridge(scene):
    """Offer the actual Main surface, before JPEG, only for the numbered local test movie."""
    view = scene["wayland"]["LIVI"]
    require(os.getenv("A3_RECORD") == "1" and os.getenv("A3_ARCHIVE_SIMULATED") == "1"
            and os.getenv("A3_WAYLAND_VIDEO") == "1" and not os.getenv("A3_ROAD_RUN")
            and view["width"] == movie.W and view["height"] - observe.TITLE == movie.H,
            "Expected an isolated parked Main capture")
    seq = expired = repeated = late = due = 0
    last_id = -1
    with cluster.output_directory("/frames") as fd:
        print(json.dumps(dict(event="ready", window=scene["x11_weston"], surface=view["surface"],
                              width=movie.W, height=movie.H, screen="main", clip=movie.NAME)), flush=True)

        def expire():
            nonlocal due, expired
            if due and time.monotonic_ns() >= due:
                cluster.discard(fd, cluster.CURRENT)
                due = 0
                expired += 1

        def forward(stamp, pixels, digest, meta):
            nonlocal seq, due, repeated, last_id, late
            require(meta["capture"] == "weston" and meta["surface"] == view["surface"],
                    "Wrong Main surface")
            index = meta["video_id"]
            if index is None:
                if due:
                    cluster.discard(fd, cluster.CURRENT)
                    due = 0
                return None
            require(type(index) is int and last_id <= index < movie.COUNT and index >= 0,
                    "Unexpected movie restart or frame order")
            if index == last_id:
                repeated += 1
                return None
            last_id = index
            if time.monotonic_ns() - stamp >= cluster.RETAIN_NS or not cluster.publish(
                    fd, seq + 1, stamp, movie.W, movie.H, digest, memoryview(pixels).cast("B")):
                late += 1
                return None
            seq += 1
            due = stamp + cluster.RETAIN_NS
            return seq

        try:
            yield forward, expire
        finally:
            print(json.dumps(dict(event="stopped", published=seq, expired=expired,
                                  unchanged=repeated, late=late)), flush=True)


@contextmanager
def pair(display, scene):
    """Renew the scene proof early. Never wait for a subprocess in the sampling loop."""
    checked = verify(display, scene)
    require(observe.EXT.XShmQueryExtension(display), "Xvfb MIT-SHM unavailable")
    a, b = scene["wayland"]["LIVI"], scene["wayland"]["Cluster"]
    split = b["x"] - a["x"]
    previous, renewal = {}, None
    with (observe.shared_image(display, split + b["width"]) as (image, canvas),
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="scene") as verifier):
        def sample():
            nonlocal checked, renewal
            now = time.monotonic_ns()
            checked, renewal = fresh_scene(checked, renewal, now)
            if renewal is None and now - checked >= 250_000_000:
                renewal = verifier.submit(verify_scene, scene)
            verify_owner(display, scene)
            require(observe.EXT.XShmGetImage(display, scene["x11_weston"], image, a["x"], a["y"], 0xffffff),
                    "Weston capture failed")
            stamp = time.monotonic_ns()
            checked, renewal = fresh_scene(checked, renewal, stamp)
            return tuple(changed(canvas, scene["wayland"], stamp, previous))
        try:
            yield sample
        finally:
            if renewal is not None:
                renewal.result()


def snapshot(scene, path):
    with cluster.private_display() as display, pair(display, scene) as sample:
        result = Image.new("RGB", (3200, 720))
        for name, width, _, pixels, _ in sample():
            image = Image.frombytes("RGB", (width, 720), pixels.tobytes(), "raw", "BGRX")
            result.paste(image, (0 if name == "main" else 1280, 0))
        result.save(path)


def parked(client):
    gear = "Vehicle.Powertrain.Transmission."
    brake = "Vehicle.Chassis.ParkingBrake.IsEngaged"
    values = client.get(["Vehicle.Speed", "Vehicle.IsMoving", gear+"SelectedGear", gear+"IsParkLockEngaged", brake])
    require(float(values["Vehicle.Speed"]) == 0 and values["Vehicle.IsMoving"] == "false"
            and values[gear+"SelectedGear"] == "126" and values[gear+"IsParkLockEngaged"] == "true"
            and values[brake] == "true", "Parked simulator required")


def visible(live):
    path = live / "main.frame"
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        item = json.loads(stream.readline(4096))
    require(item["screen"] == "main" and item["capture"] == "weston", "Wrong capture source")
    return item["video_id"]
