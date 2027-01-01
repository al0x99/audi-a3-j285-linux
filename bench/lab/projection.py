#!/usr/bin/env python3
"""Local input to the emulated player. Never read or write the A1 framebuffer."""
import argparse
import asyncio
from contextlib import nullcontext
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
import zlib

if __package__:
    from .bench import LINUX, LIVE, RUNS, VIEW, atomic
    from .video.standstill import parked
else:
    from bench import LINUX, LIVE, RUNS, VIEW, atomic
    from video.standstill import parked
import mmi_j285_viewer as viewer


SIZE = 539 * 384 * 3
NAME = "projection.bgr"
KINDS = ("video", "navigation", "phone")
PLAYER_TIMING = os.environ.get("A3_PLAYER_TIMING") == "1"
PLAYER_RECHECK = os.environ.get("A3_PLAYER_RECHECK") == "1"
PLAYER_TILE = os.environ.get("A3_PLAYER_TILE") == "1"
PLAYER_DOM = os.environ.get("A3_PLAYER_DOM") == "1"


def browser_module(*, compressed=False):
    """Keep the original annotation check, capture identity, hash and POST."""
    module = (VIEW / "mmi_j285_video.js").read_text()
    substitutions = {
        "const root = visible ? capture(doc, source) : null;": """
    const player = screen === 'RADIO_FPK_PLAYER' || screen?.startsWith('MEDIA_FPK_PLAYER_');
    const picture = player ? await localPicture(instance, signal) : null;
    if (picture) nextSample = now + 85;
    const root = visible && !picture ? capture(doc, source) : null;""",
        "const key = root ?": "const key = picture ? picture.stamp : root ?",
        "const data = key &&": "const data = picture ? picture.pixels : key &&",
        "body:data || new Uint8Array()": "body:data ? new Blob([data]) : new Uint8Array()",
        "headers['X-FPK-Video'] = next;": """
      if (picture) headers['X-Lab-Projection'] = picture.stamp;
      headers['X-FPK-Video'] = next;""",
    }
    if compressed:
        # Playwright's local-only request filter copies the POST through the driver.
        # Keep the digest of the complete uncompressed BrowserFpk raster.
        substitutions["body:data || new Uint8Array()"] = "body:wire"
        compress = "picture"
        payload = "picture.bgr" if PLAYER_TILE else "data"
        codec = "'bgr-deflate'" if PLAYER_TILE else "'deflate'"
        if PLAYER_DOM:
            # Keep the entire native player surface, with no projection timestamp.
            compress = "picture || (player && data)"
            payload = "picture ? picture.bgr : data" if PLAYER_TILE else "data"
            codec = f"picture ? {codec} : 'dom-deflate'"
        substitutions["const result = await fetch('/x86/video',"] = """
    let wire;
    if (%s) {
      // Keep projected frames in ArrayBuffers. Blob conversion failed in L9869.
      const bytes = new Response(%s).body;
      wire = await new Response(bytes.pipeThrough(new CompressionStream('deflate'))).arrayBuffer();
      headers['X-Lab-Raster'] = %s;
    } else {
      wire = data ? new Blob([data]) : new Uint8Array();
    }
    const result = await fetch('/x86/video',""" % (compress, payload, codec)
        if PLAYER_TIMING:
            substitutions[".pipeThrough(new CompressionStream('deflate'))).arrayBuffer();"] = (
                ".pipeThrough(new CompressionStream('deflate'))).arrayBuffer().catch(playerFailure('compress'));")
            substitutions["body:wire});"] = "body:wire}).catch(playerFailure('post'));"
            substitutions["if (picture) nextSample = now + 85;"] = """const loaded = performance.now();
    if (picture) nextSample = now + 85;"""
            substitutions["const result = await fetch('/x86/video', {method:'POST'"] = """const submitted = performance.now();
    const result = await fetch('/x86/video', {method:'POST'"""
            substitutions["if (!result.ok) {"] = """if (picture) console.info('BrowserFpk timing ' + JSON.stringify({
      stamp:picture.stamp, status:result.status, read_us:Math.round((loaded-now)*1000),
      build_us:Math.round((submitted-loaded)*1000), post_us:Math.round((performance.now()-submitted)*1000),
      receiver_us:result.headers.get('X-Lab-Receiver-Us')
    }));
    if (!result.ok) {"""
        if PLAYER_RECHECK:
            # Only the fallback DOM can take a full source change to rasterize. A second
            # read may replace it, but must still pass the original screen and band checks.
            substitutions["const picture = player ?"] = "let picture = player ?"
            substitutions["const key = picture ?"] = "let key = picture ?"
            substitutions["const data = picture ?"] = "let data = picture ?"
            timing = ""
            if PLAYER_TIMING:
                substitutions["const loaded = performance.now();"] = "let loaded = performance.now();"
                timing = """const checked = performance.now();
      console.info('BrowserFpk recheck ' + JSON.stringify({
        stamp:fresh?.stamp || null, elapsed_us:Math.round((checked-now)*1000),
        retry_us:Math.round((checked-retry)*1000)
      }));
      if (fresh) loaded = checked;"""
            substitutions["const next = data ?"] = """
    if (player && !picture && data && !signal.aborted &&
        source === doc.querySelector('au3-fpk') &&
        (source?.querySelector('au3-fpk-screen')?.id || '') === id && matches(doc, band)) {
      const retry = performance.now();
      const fresh = await localPicture(instance, signal);
      """ + timing + """
      if (fresh) {
        picture = fresh;
        key = fresh.stamp;
        data = fresh.pixels;
        nextSample = retry + 85;
      }
    }
    const next = data ?"""
    for anchor, replacement in substitutions.items():
        if module.count(anchor) != 1:
            raise RuntimeError(f"Unknown BrowserFpk renderer near {anchor!r}")
        module = module.replace(anchor, replacement)
    return module + "\n" + Path(__file__).with_suffix(".js").read_text()


def decode_raster(data, *, tile=False):
    expected = SIZE if tile else viewer.FRAME_BYTES
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(data, expected + 1)
    except zlib.error as exc:
        raise ValueError("Invalid compressed frame") from exc
    if len(raw) != expected or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ValueError("Expected one complete BrowserFpk raster")
    if tile:
        # Rebuild the exact BGRX surface before checking the original full-frame digest.
        surface = bytearray(viewer.FRAME_BYTES)
        for row in range(384):
            dst = ((206 + row) * 1920 + 691) * 4
            src = row * 539 * 3
            for channel in range(3):
                surface[dst + channel:dst + 539 * 4:4] = raw[src + channel:src + 539 * 3:3]
        return bytes(surface)
    return raw


def movie_parked(vehicle, sample_us):
    """Recheck the road state at GET, POST and composition for both decoder rates."""
    if not parked(vehicle):
        return False
    try:
        base = vehicle.directory.parent
        owner = json.loads(viewer.read_private(base / "active.json", 4096))
        run = Path(owner["root"]).parent
        if run != base / "runs" / owner["run"]:
            return False
        # The viewer can predate the phone and have a different environment.
        try:
            profile = json.loads(viewer.read_private(run / "phone-movie.json", 4096))
        except FileNotFoundError:
            # A local clip without a road controller has only the SPI observation.
            return not (run / "phone-content.json").exists()
        road = json.loads(viewer.read_private(run / "drives/latest.json", 4096))
        page = json.loads(viewer.read_private(run / "phone-content.json", 4096))
        since = road["parked_since_us"]
        return (profile["instance"] == viewer.mmi_instance(vehicle.directory)
                and profile["run"] == page["run"] == road["run"] == owner["run"]
                and page["content"] == "video" and max(profile["host_us"], page["host_us"]) <= sample_us
                and road["format"] == 1 and road["source"] == "SIMULATED"
                and 0 <= viewer.host_us() - road["host_us"] <= 500_000
                and road["speed_kmh"] == 0 and road["selector"] in ("P", "N")
                and type(since) is int and 0 <= since <= sample_us)
    except (OSError, ValueError, TypeError, KeyError):
        return False


class PlayerOutput(viewer.ClusterOutput):
    """Keep the original annotation and pixel checks. Recheck selection and Park at each sample."""
    def __init__(self, directory, vehicle):
        super().__init__(directory)
        self.lock = threading.RLock()
        self.vehicle = vehicle
        self.request = threading.local()
        self.offer = None

    def allowed(self, stamp):
        match = re.fullmatch(r"(video|navigation|phone):([0-9]{1,20}):([0-9]{1,20})", stamp)
        if not match:
            return False
        current = current_offer(self.directory, self.instance, self.vehicle)
        if not current:
            return False
        kind, number, latest, first, _ = current
        sample = int(match[3])
        # A newer frame of this selection can arrive before the previous POST.
        # Replacing or reconnecting a source always starts a new interval.
        return (kind == match[1] and first <= sample <= latest
                and (sample != latest or int(match[2]) == number)
                and 0 <= viewer.host_us() - sample <= 500_000
                and (kind != "video" or movie_parked(self.vehicle, sample)))

    def picture(self, instance, annotation, screen, digest, data):
        stamp = getattr(self.request, "stamp", None)
        with self.lock:
            if stamp is not None and (not self.allowed(stamp) or not data):
                return False
            if (PLAYER_RECHECK and stamp is None and data
                    and (screen == "RADIO_FPK_PLAYER" or screen.startswith("MEDIA_FPK_PLAYER_"))
                    and current_offer(self.directory, instance, self.vehicle)):
                return False
            if not super().picture(instance, annotation, screen, digest, data):
                return False
            if data:
                self.offer = stamp
                if PLAYER_TIMING and stamp:
                    self.request.accepted_us = self.video["video_host_us"]
            return True

    def sample(self):
        with self.lock:
            if self.video and self.offer and not self.allowed(self.offer):
                self.drop_video()
            last = self.received if self.hmi is not None else None
            result = super().sample()
            if last is not None and self.hmi is None:
                # The browser can see a later HTTP response after the producer has already stopped.
                logging.getLogger(__name__).warning(
                    "FPK annotations cleared at host_us=%d last_received_us=%d", viewer.host_us(), last
                )
            return result


def current_offer(directory, instance, vehicle, *, pixels=False):
    """Read the selection and raster from one atomic publication, even across a rename."""
    try:
        if not instance or instance != viewer.mmi_instance(directory):
            return None
        with os.fdopen(os.open(directory / NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return None
            header = stream.readline(192)
            if not header.endswith(b"\n") or info.st_size != len(header) + SIZE:
                return None
            owner, kind, *numbers = header[:-1].decode("ascii").split(":")
            if (owner != instance or kind not in KINDS or len(numbers) != 3
                    or not all(n.isdecimal() and len(n) <= 20 for n in numbers)):
                return None
            number, sample, first = map(int, numbers)
            if (not 0 < first <= sample or not 0 <= viewer.host_us() - sample <= 500_000
                    or (kind == "video" and not movie_parked(vehicle, sample))):
                return None
            body = stream.read(SIZE + 1) if pixels else None
            if pixels and len(body) != SIZE:
                return None
            return kind, number, sample, first, body
    except (OSError, ValueError, KeyError, TypeError):
        return None


def receive(directory, instance, vehicle):
    offer = current_offer(directory, instance, vehicle, pixels=True)
    if not offer:
        return None, None
    kind, number, sample, _, body = offer
    return f"{kind}:{number}:{sample}", body


def publish(instance, kind, number, pixels, *, sample_us=None, first_us=None):
    if kind not in KINDS or len(pixels) != SIZE or type(number) is not int or number < 0:
        raise ValueError("Expected a numbered 539x384 BGR24 picture")
    stamp = viewer.host_us() if sample_us is None else sample_us
    first = stamp if first_us is None else first_us
    if type(first) is not int or type(stamp) is not int or not 0 < first <= stamp:
        raise ValueError("Invalid source interval")
    atomic(LIVE / NAME, f"{instance}:{kind}:{number}:{stamp}:{first}\n".encode("ascii") + pixels)
    return stamp


def session(run):
    owner = json.loads(viewer.read_private(LINUX / "active.json", 4096))
    instance = viewer.mmi_instance(LIVE)
    if (owner["run"] != run or not instance or Path(owner["root"]).parent != RUNS / run
            or viewer.mmi_instance(Path(owner["root"])) != instance):
        raise ValueError("Run and viewer do not match")
    return instance


async def feed_phone(car, run):
    """Feed the independent phone's centre tile without starting another UART peer."""
    import numpy as np
    import menus
    from phone.movie import Movie, SAMPLE_US
    instance = session(run)
    root = Path(json.loads((LINUX / "active.json").read_bytes())["root"])
    native = bool(car.args.movie and car.args.road) and os.environ.get("A3_PAIRED_MOVIE_NATIVE") == "1"
    if native:
        car.note("projection.native_movie", interval_us=0)
    movie = (Movie(car.args.movie, car.args.output, interval_us=0 if native else SAMPLE_US)
             if car.args.movie else nullcontext())

    def selection():
        try:
            car.linked = menus.paired(menus.load(root / "fpk.json"), "Audio", viewer.host_us())
        except (OSError, ValueError, KeyError):
            car.linked = False
        return car.shown if car.linked else "instruments"

    def current():
        return (not car.stopped.is_set() and car.phone is peer and selection() == selected
                and viewer.mmi_instance(LIVE) == instance)

    previous = peer = last = first = None
    with (LIVE / "projection.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if car.args.movie and car.args.road:
            car.write_state("movie", instance=instance, interval_us=0 if native else SAMPLE_US)
        try:
            async with movie as decoder:
                while not car.stopped.is_set() and viewer.mmi_instance(LIVE) == instance:
                    # A live zero-interval decoder already awaits the next actual frame.
                    if not (native and car.shown == "video" and car.video_enabled):
                        await asyncio.sleep(.05 if car.shown == "video" else .1)
                    selected = selection()
                    if selected != previous or car.phone is not peer:
                        (LIVE / NAME).unlink(missing_ok=True)
                        previous, peer = selected, car.phone
                        first = last = None
                        car.note("projection.selected", content=selected)
                    if decoder:
                        enabled = car.update_permission()
                        pair = await decoder.sample(parked=enabled)
                        # The peer, display or parked interval may change during decoding and desk I/O.
                        if not current() or (enabled and not car.update_permission()):
                            (LIVE / NAME).unlink(missing_ok=True)
                            first = None
                            continue
                        if (enabled and selected == "video" and pair
                                and car.movie_allowed(pair[1]) and car.movie_current(pair[1])):
                            number, source_us, tile, jpeg = pair
                            stamp = publish(instance, "video", number, tile, sample_us=source_us, first_us=first)
                            if first is None:
                                first = stamp
                            # A slow filesystem write can outlive the source or its permission.
                            if not (car.update_permission() and car.movie_current(source_us)
                                    and car.movie_allowed(source_us) and viewer.mmi_instance(LIVE) == instance):
                                (LIVE / NAME).unlink(missing_ok=True)
                                first = None
                                car.note("projection.retired", number=number, age_us=viewer.host_us() - source_us)
                                continue
                            await car.movie_picture(number, source_us, jpeg)
                            if not current() or not car.update_permission() or not car.movie_current(source_us):
                                (LIVE / NAME).unlink(missing_ok=True)
                                first = None
                                car.note("projection.retired", number=number, age_us=viewer.host_us() - source_us)
                            continue
                        if not enabled and selected == "video":
                            (LIVE / NAME).unlink(missing_ok=True)
                            first = None
                    if car.phone and car.window and selected in ("map", "phone", "music"):
                        head, body = car.window
                        if (last == head["seq"] or head.get("content") != selected
                                or not 0 <= time.time_ns() // 1000 - head["sample_us"] < 500_000):
                            continue
                        last = head["seq"]
                        x, y, w, h = head["area"]
                        if not (x <= 691 and y <= 206 and x + w >= 1230 and y + h >= 590):
                            raise ValueError("Incomplete phone picture")
                        # The stock dials and horizontal bands overlap the outer edges.
                        left, top, width, height = car.area
                        tile = np.zeros((384, 539, 3), np.uint8)
                        tile[top-206:top-206+height, left-691:left-691+width] = (
                            np.frombuffer(body, np.uint8).reshape(h, w, 4)[top-y:top-y+height, left-x:left-x+width, :3])
                        stamp = publish(instance, "navigation" if selected == "map" else "phone", last,
                                        tile.tobytes(), first_us=first)
                        if first is None:
                            first = stamp
                        car.samples[last & 4095] = head["sample_us"], last
                        car.log.append(("offer", last, head["sample_us"], stamp, 0, 0, SIZE))
                        car.meters["raster"].add(time.time_ns() // 1000 - head["sample_us"])
        finally:
            (LIVE / NAME).unlink(missing_ok=True)
            car.stopped.set()


def play(run, movie, seconds, fps):
    instance = session(run)
    command = ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
               "-stream_loop", "-1", "-i", str(movie.resolve(strict=True)), "-an", "-sn",
               # The inner arcs shade up to 19 px of each side on the classic dial layout.
               "-vf", f"fps={fps},scale=496:384:force_original_aspect_ratio=decrease,"
               "format=bgr24,pad=539:384:(ow-iw)/2:(oh-ih)/2",
               "-threads", "1", "-frames:v", str(seconds * fps), "-f", "rawvideo", "pipe:1"]
    with (LIVE / "projection.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with subprocess.Popen(command, stdout=subprocess.PIPE) as decoder:
            try:
                start = time.monotonic()
                offered = 0
                first = None
                for number in range(seconds * fps):
                    body = decoder.stdout.read(SIZE)
                    if len(body) != SIZE:
                        raise RuntimeError(f"Short decoded picture at {number}")
                    delay = start + number / fps - time.monotonic()
                    if delay < -1 / fps:
                        continue
                    time.sleep(max(delay, 0))
                    if viewer.mmi_instance(LIVE) != instance:
                        break
                    stamp = publish(instance, "video", number, body, first_us=first)
                    if first is None:
                        first = stamp
                    offered += 1
                else:
                    decoder.stdout.close()
                    if decoder.wait(timeout=3):
                        raise RuntimeError("Decoder failed")
                print(json.dumps(dict(run=run, source=movie.name, fps=fps, offered=offered,
                                      elapsed_s=time.monotonic() - start)))
            finally:
                (LIVE / NAME).unlink(missing_ok=True)
                if decoder.poll() is None:
                    decoder.terminate()


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    parser.add_argument("movie", type=Path)
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--fps", type=int, default=10)
    args = parser.parse_args()
    if (not re.fullmatch("L[0-9]{3,5}", args.run) or not args.movie.is_file()
            or not 1 <= args.seconds <= 3600 or not 1 <= args.fps <= 60):
        parser.error("Provide a live run, local file, 1..3600 seconds and 1..60 fps")
    play(args.run, args.movie, args.seconds, args.fps)
