"""Feed the offline map to the video input of a cluster that runs without the P3853.

lab/run.py NAME --standalone --mmi-peer navigation uses this module. One thread draws the
map, one drives the simulated car through the vehicle input, the runner thread of K28
publishes the pictures. The speed that moves the map is the one that the SPI exchange with
the cluster has confirmed. Pictures: HYBRID. Position, speed and route: SIMULATED.
"""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import shutil
import capture
import json
import struct
import threading
import time
import zlib

from bench import LINUX, LIVE, save, sha256
import bap
import bench_movie
import mmi_j285_lab as k28
import mmi_peer
from navigation_provider import ZONE, OpenMap, Route, Trip
from navigation_render import STYLES, MapRenderer, bgrx

PAGE_SECONDS = 5
FRAME_US = 80000  # offers of a new picture, the cluster samples its input at about 10 Hz


# Extra read-only probes for SW0088. Preserve all standard observation indices.
NAV_SITES = """
36 1cde58b navi.fsg.input mem
36 1cde4c7 navi.fsg.source mem
36 1cde4e3 navi.fsg.passed mem
36 1cde51a navi.fsg.defaulted mem
36 b41550 navi.fsg.write mem
36 18747b navi.connected mem
36 1874e4 navi.mode mem
36 187502 navi.fsg.read mem
36 18750b navi.gates rbx rdx
36 f9c05e navi.init.connected mem
36 f9c071 navi.init.fsg mem
36 f9c08b navi.init.defect mem
36 f9c09d navi.tab mem
36 f9c124 navi.init.write mem
"""


def mark(raster, number):
    """16-bit video id, LSB first. Second row is its complement. Only the offered BGRX changes."""
    if not 1 <= number <= 65535:
        raise ValueError("Marker outside the unique range")
    colors = (bytes((37, 43, 205, 0)), bytes((209, 229, 31, 0)))
    raw = bytearray(raster)
    for row in range(2):
        line = b"".join(colors[(number >> bit & 1) ^ row] * 8 for bit in range(16))
        for y in range(272 + row*8, 280 + row*8):
            start = (y * 1920 + 896) * 4
            raw[start:start + len(line)] = line
    return bytes(raw)


class Navigation:
    def __init__(self, options, output):
        self.output, self.options = output, options
        self.test = options.nav_fsg is not None
        self.movie = bench_movie.Movie(options.nav_bench_film, output) if options.nav_bench_film else None
        self.fixed = self.test and not options.nav_drive
        self.when = datetime(2026, 12, 29, 10, 0, tzinfo=ZONE) if self.fixed else None
        self.trip = Trip(Route(OpenMap()))
        self.trip.metres = options.nav_start
        self.trip.heading = self.trip.route.ahead(self.trip.route.locate(options.nav_start)[0], 9)
        self.renderer = MapRenderer(self.trip.route)
        self.renderer.draw(self.trip.state(self.when), self.style(0))  # the first tiles, before the cluster starts
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.frame = None
        self.captures = 0
        self.error = None
        self.peer = None
        self.confirmed = dict(speed_kmh=0, seq=0)
        self.moving = False
        self.toured, self.page = None, 0
        self.threads = [threading.Thread(target=self.guard, args=(work,), name="navigation", daemon=True)
                        for work in (self.draw, self.drive)]

    def style(self, seconds):
        wanted = self.options.nav_style
        return wanted if wanted in STYLES else ("night", "day")[int(seconds // 30) % 2]

    def guard(self, work):
        try:
            work()
        except Exception as error:
            self.error = error

    def drive(self):
        """Simulated driver. It asks for a speed, the vehicle peer sends it on SPI."""
        speed, sequence, instance, last = 0.0, 0, None, time.monotonic()
        while not self.stop.wait(.1):
            now = time.monotonic()
            step, last = min(now - last, .5), now
            try:
                state = json.loads((LIVE / "vehicle.json").read_bytes())
            except (OSError, ValueError):
                continue
            if instance != state["instance"]:
                instance, sequence = state["instance"], state["seq"]
            self.confirmed = state
            if not self.options.nav_drive:
                continue
            with self.lock:
                self.moving = self.moving or self.shown()
                wanted = self.trip.route.recommended(self.trip.metres) if self.moving else 0
                arrived = self.trip.metres > self.trip.route.length - 3
            wanted = 0 if arrived else max(wanted, 5) if self.moving else 0
            speed = min(wanted, speed + 6 * step) if wanted > speed else max(wanted, speed - 9 * step)
            if state["seq"] < sequence:
                continue  # the cluster has not confirmed the previous request yet
            key = self.tour(now)
            sequence += 1
            gear = 1 + sum(speed > limit for limit in (18, 32, 48, 66))
            body = dict(instance=instance, seq=sequence, speed_kmh=round(speed),
                        tach_rpm=round(max(850, speed * (112, 64, 45, 35, 28)[gear - 1])), host_us=k28.mono_us())
            if key:
                body["key"] = key
            pending = LIVE / ".vehicle-request.tmp"
            pending.write_text(json.dumps(body))
            pending.replace(LIVE / "vehicle-request.json")

    def state(self):
        with self.lock:
            return self.trip.state(self.when)

    def fsg(self):
        delay, start = self.options.nav_normal_after, self.peer.first_navi
        if delay and start and time.monotonic() - start >= delay:
            return 0
        return self.options.nav_fsg or 0

    def tour(self, now):
        """Leave the map after a while and turn the pages of the board computer with the wheel."""
        if not self.options.nav_tour or not self.moving:
            return None
        self.toured = self.toured or now
        elapsed = now - self.toured
        if elapsed < self.options.nav_tour:
            return None
        self.peer.wanted = mmi_peer.CONTEXTS["computer"]
        page = int((elapsed - self.options.nav_tour) // PAGE_SECONDS)
        if page <= self.page or not self.shown():
            return None
        self.page = page
        return "down"

    def shown(self):
        cluster = self.peer.cluster if self.peer else None
        return bool(cluster and cluster["state"] == 3 and cluster["context"] & 0xf0 == self.peer.wanted)

    def draw(self):
        last = begin = time.monotonic()
        with (self.output / "navigation.jsonl").open("x", buffering=1) as log:
            while not self.stop.is_set():
                now = time.monotonic()
                with self.lock:
                    self.trip.advance(self.confirmed["speed_kmh"], now - last)
                    state = self.trip.state(self.when)
                last = now
                style = self.style(now - begin)
                pixels = bgrx(self.renderer.draw(state, style))
                spent = time.monotonic() - now
                self.captures += 1
                self.frame = dict(video_capture=self.captures, video_host_us=k28.mono_us(), video_style=style), pixels
                log.write(json.dumps(dict(state, capture=self.captures, host_us=k28.mono_us(), style=style,
                                          draw_ms=round(spent * 1000, 1), vehicle_seq=self.confirmed["seq"]),
                                     ensure_ascii=False) + "\n")
                k28.board.private_directory(LIVE)
                save(LIVE / "navigation.json", dict(state, style=style))
                self.stop.wait(max(.005, FRAME_US / 1e6 - (time.monotonic() - now)))

    def close(self):
        self.stop.set()
        for thread in self.threads:
            thread.join(5)
        if self.movie:
            self.movie.report()
        (LIVE / "navigation.json").unlink(missing_ok=True)


def cluster_input(navigation):
    """K28 transport with our pictures instead of the files of the P3853 viewer."""

    class PeerInput(capture.cluster_recorder()):
        def __init__(self, path, output, root, source, band, video=False):
            super().__init__(path, output, root, source, band, video)
            manager = LINUX / "assets/mcp_displaymanager"
            self.compositor = mmi_peer.compositor(manager)
            self.counter, self.layout, self.lines = 0, None, None
            self.instance = f"LAB-PEER-{output.name}-{k28.mono_us()}"
            save(output / "navigation.json", dict(
                origin=dict(gauges="NATIVE", map="HYBRID" if not navigation.movie else "SIMULATED-FILM",
                            route="SIMULATED", mmi="SIMULATED"),
                compositor_sha256=sha256(manager), length_m=round(navigation.trip.route.length),
                map={k: navigation.trip.route.map.data[k] for k in ("name", "attribution", "licence", "timestamp")},
                manoeuvres=navigation.trip.route.manoeuvres))

        def live(self, now):
            if navigation.error is not None:
                raise navigation.error
            peer = navigation.peer
            movie = navigation.movie
            picture = movie.sample(bool(peer.first_navi and time.monotonic() - peer.first_navi >= 6
                                        and navigation.shown())) if movie else None
            offered = navigation.frame
            if offered is None or offered[0]["video_host_us"] > now or not peer.context:
                return
            self.due = now + FRAME_US
            video = peer.context == peer.wanted != mmi_peer.CONTEXTS["computer"]
            layout = (peer.context, 1, 2 if video else 1)
            if layout != self.layout:
                self.counter += 1
                self.layout = layout
                self.lines = mmi_peer.annotation(*layout, counter=self.counter, background=0 if video else 1)
            self.band, dm = self.compositor.compose(self.lines)
            frame = self.compositor.frame
            data = dict(source="LAB-PEER", instance=self.instance, frame=frame, host_us=now,
                        hmi_counter=self.counter, dm_counter=dm[3], context=peer.context,
                        sha256=hashlib.sha256(self.band).hexdigest())
            if video:
                info, raster = offered
                source = "OPEN-MAP"
                if picture:
                    source = "SIMULATED-FILM"
                    movie_info, raster = picture
                    info = {**info, **movie_info, "video_style": "simulated-film"}
                    data["host_us"] = movie_info["video_host_us"]
                self.image = mark(raster, self.video_id + 1) if navigation.test else raster
                data.update(info, video_source=source, video_frame=frame, video_format="BGRX",
                            video_width=1920, video_height=720, video_sha256=hashlib.sha256(self.image).hexdigest())
            return data, self.band

        def raster(self, data):
            if self.image is None:
                return 0, 0
            self.video_id += 1
            crc = zlib.crc32(self.image)
            temp = self.root / "csi-video.tmp"
            with temp.open("wb") as stream:
                stream.write(struct.pack("<II", self.video_id, crc))
                stream.write(self.image)
            temp.replace(self.root / f"csi-video-{self.video_id & 1}.bin")
            return self.video_id, crc

    return PeerInput


@contextmanager
def session(options, output):
    """Replace the P3853 partner and the CSI source of K28 for this run only."""
    navigation = Navigation(options, output)

    @contextmanager
    def partner(root, *, live, media, viewer):
        if not live or viewer != LIVE:
            raise ValueError("The synthetic peer needs a live run")
        navigation.peer = mmi_peer.Peer(root, output, options.mmi_peer, single=navigation.test)
        (root / "mmi.log").write_text("No P3853 in this run. MMI end of the serial link: lab/mmi_peer.py, SIMULATED.\n")
        navigation.peer.start()
        service = (bap.Vehicle(root, output, navigation.state, fsg=navigation.fsg, fixed=navigation.fixed)
                   if options.bap_nodes else None)
        if service:
            service.start()
        for thread in navigation.threads:
            thread.start()
        try:
            yield navigation.peer
        finally:
            if service:
                service.close()
            navigation.close()
            navigation.peer.close()
            for name in ("bap-tx.bin", "bap-rx.bin"):
                if (root / name).is_file():
                    shutil.copyfile(root / name, output / name)
            if service and service.error:
                raise service.error

    original = k28.board.partner, k28.ClusterInput, k28.DISPLAY_SITES
    if navigation.test:
        k28.DISPLAY_SITES += NAV_SITES
    k28.board.partner, k28.ClusterInput = partner, cluster_input(navigation)
    try:
        yield navigation
    finally:
        k28.board.partner, k28.ClusterInput, k28.DISPLAY_SITES = original
