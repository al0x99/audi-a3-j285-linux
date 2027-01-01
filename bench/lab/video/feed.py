"""Paced output of the player to the CSI input of the cluster, and the check on the A1 plane.

Presenter: every new film picture is drawn once and sent at its due time minus the measured
delay of the cluster. Observer: reads every A1 latch from the live bus, decodes the picture
number out of the pixels and compares its time with the moment its sound is heard.
"""
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import json
import statistics
import struct
import threading
from typing import NamedTuple
import zlib

import numpy as np
from PIL import Image

import bus
from phone import ring as csi
from phone.cluster_stream import ClusterStream
from phone.kombi import AUDIO, HEAD_UNIT
import mmi_j285_viewer as viewer

from .ring import now_us
from .screen import HEIGHT, WIDTH, read_mark

PREPARE_US = 9_000                           # Drawing, checksum and annotation of one picture
BEAT_US = 40_000                             # The annotations must stay young while nothing moves
OVERLAY_US = 4_000_000
LEAD_LIMIT = 400_000


def synchronized(unit, state):
    """The last status stays in the head unit after a UART disconnect."""
    return bool(state["synchronized"] and (not hasattr(unit, "worker") or unit.poll() is None))


def granted(unit, state, context):
    cluster = state["cluster"]
    return (context == state["context"] == AUDIO and state["granted"] and synchronized(unit, state)
            and len(cluster) > 2 and cluster[1] == AUDIO and cluster[2] & 15 == HEAD_UNIT)


class Sent(NamedTuple):
    due_us: int
    sent_us: int
    number: int
    raster: int
    area: tuple
    pixels: np.ndarray


class Stream(ClusterStream):
    """Use ClusterStream.send to compose the band from the current context at send time."""

    def picture(self, canvas, due_us, number):
        identity = self.raster(memoryview(canvas).cast("B"))
        if self.ring:                        # Free bytes of the raster page, for recorders
            at = 4096 + csi.FRAMES * csi.FRAME + identity % csi.RASTERS * csi.RASTER
            struct.pack_into("<QII", self.ring.map, at + 8, due_us, number & 0xffffffff, 1)
        return identity


class Presenter(threading.Thread):
    def __init__(self, player, screen, stream, lock, context, area, keep=48):
        super().__init__(name="presenter", daemon=True)
        self.player, self.screen, self.stream, self.lock_state, self.area = player, screen, stream, lock, area
        self.context = context
        self.permitted = stream is None
        self.stop, self.error = threading.Event(), None
        self.lead_us = 60_000 if stream else 0
        self.sent, self.keep = OrderedDict(), keep
        self.rows, self.cover = [], None
        self.fresh = threading.Condition()   # For the page in offline mode
        self.shown, self.frame, self.capture = 0, None, None
        self.raster_locked = None

    def run(self):
        try:
            self.loop()
        except Exception as error:
            self.error = error
            raise

    def loop(self):
        last, beat, page, generation = None, 0, None, None
        while not self.stop.is_set():
            area = self.area()
            if area != self.screen.area:
                self.screen.place(area)
                self.player.resize(area[2:])
                self.sent.clear()
                last = page = self.raster_locked = None
            locked, now = self.lock_state.locked, now_us()
            with self.player.lock:
                self.player.advance()
                chosen = self.player.take(now + self.lead_us + PREPARE_US)
                state = self.player.state()
            if generation != state["generation"]:
                generation = state["generation"]
                self.sent.clear()
                last = page = None
            if chosen:
                last = chosen
            if self.stream:
                unit = self.stream.head_unit
                if not self.permitted or not granted(unit, unit.snapshot(), self.context):
                    # The cluster needs the annotations even before it synchronizes.
                    self.sent.clear()
                    page = self.raster_locked = None
                    if now - beat >= BEAT_US:
                        self.send()
                        beat = now_us()
                    self.stop.wait(.005)
                    continue
            overlay = state if state["paused"] or now - self.player.changed_us < OVERLAY_US else None
            key = locked, overlay and tuple(overlay[k] for k in ("paused", "volume", "muted", "title"))
            if locked:
                key += int(state["position"]), self.lock_state.reason, state["title"], id(self.cover)
            if (locked or last) and (key != page or (chosen and not locked)):
                if locked:
                    self.sent.clear()
                    self.screen.canvas.fill(0)
                    self.screen.page(state, self.cover, self.lock_state.reason)
                    due, number = now, -1
                else:
                    due, _, number, pixels = last
                    # The old decoder can still be playing while a smaller VIEW
                    # warms up. Never let those pixels escape the new rectangle.
                    w, h = area[2:]
                    top = max(0, (pixels.shape[0] - h) // 2)
                    left = max(0, (pixels.shape[1] - w) // 2)
                    pixels = pixels[top:top + h, left:left + w]
                    self.screen.film(pixels, number, overlay)
                new = bool(chosen) and not locked and not state["paused"]
                if self.publish(due if new else now, number, new, locked, state):
                    page, beat = key, now_us()
                else:
                    page = None
                    self.stop.wait(.002)
                continue
            if self.stream and now - beat > BEAT_US:
                self.send()
                beat = now_us()
            self.stop.wait(.002)

    def publish(self, due, number, new, locked, state):
        """Send the canvas. A redrawn picture is not a new film picture."""
        drawn, lead = now_us(), self.lead_us
        if self.stream:
            raster = self.stream.picture(self.screen.canvas, due, number)
            self.raster_locked = locked
            if new and self.screen.marker:
                x, y, w, h = self.screen.area
                source = self.screen.canvas[y:y + h, x:x + w].copy()
        else:
            raster = self.shown + 1
            plane = self.screen.canvas.copy()
        ready = now_us()
        if new and self.stop.wait(max(0, due - lead - ready) / 1e6):
            return False
        if self.lock_state.locked != locked or state["generation"] != self.player.generation:
            self.raster_locked = None
            return False
        if self.stream:
            sent = self.send(number if new else None)
            if sent is None:
                return False
            if new and self.screen.marker:
                mark = number & 4095
                self.sent[mark] = Sent(due, sent, number, raster, self.screen.area, source)
                self.sent.move_to_end(mark)
                while len(self.sent) > self.keep:
                    self.sent.popitem(last=False)
        else:
            sent = now_us()
            with self.fresh:
                self.shown, self.frame = raster, (raster, sent, plane)
                self.fresh.notify_all()
            if self.capture:
                self.capture(self.frame, due, number, state, locked)
        if new:
            self.rows.append((number, due, drawn, ready, sent, raster, lead))
        return True

    def send(self, number=None):
        unit = self.stream.head_unit
        with unit.lock:
            show = (self.permitted and self.raster_locked == self.lock_state.locked
                    and granted(unit, unit.snapshot(), self.context))
            self.stream.send(show, film=number if show else None)
        event = self.stream.events[-1]
        return event["host_us"] if event["video_id"] else None


class Latch(NamedTuple):
    sequence: int
    latch: int
    tick: int
    latch_us: int
    scanned_us: int
    picture: int
    new: int
    light: int
    area_crc: int
    scan_crc: int
    proven: int
    changes: int
    active: int
    verified: int
    marker: int
    raster: int
    latency_us: int | None
    offset_us: int | None


def distribution(values):
    ordered = sorted(values)
    return dict(samples=len(ordered),
                median_ms=round(statistics.median(ordered) / 1000, 3) if ordered else None,
                p95_ms=round(ordered[(95 * len(ordered) - 1) // 100] / 1000, 3) if ordered else None,
                max_ms=round(ordered[-1] / 1000, 3) if ordered else None)


class Observer(threading.Thread):
    """Keep inactive latches for diagnosis, but never count them as a visible picture."""

    def __init__(self, live, presenter, output, sync=True, evidence_s=0):
        super().__init__(name="a1", daemon=True)
        self.live, self.presenter, self.output, self.sync = live, presenter, output, sync
        self.evidence_us = evidence_s * 1_000_000
        self.stop, self.error = threading.Event(), None
        self.rows, self.offsets = [], deque(maxlen=40)
        self.fresh, self.frame = threading.Condition(), None
        self.lost = self.inactive = self.verified = self.matched = 0
        self.attachments = self.latches = 0
        self.file_frames = 0
        self.opened_us = now_us()
        self.last_raster = self.last_match_us = self.saved_us = 0
        self.connected = False
        self.jobs, self.saved_state = [], None
        if self.evidence_us:
            self.writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="evidence")
            if not presenter.stream:
                presenter.capture = self.offline

    def status(self):
        return dict(connected=self.connected, attachments=self.attachments, active=self.frame is not None,
                    records=len(self.rows), latches=self.latches, file_frames=self.file_frames,
                    inactive=self.inactive, lost=self.lost, verified=self.verified, matched=self.matched)

    def run(self):
        files = viewer.Frames(self.live)
        try:
            while not self.stop.is_set():
                try:
                    source = bus.Bus(bus.published(self.live))
                except FileNotFoundError:
                    if not self.attachments:
                        self.preview_file(files)
                    self.stop.wait(.02)
                    continue
                except (OSError, ValueError):
                    self.stop.wait(.1)
                    continue
                try:
                    self.connected = True
                    self.attachments += 1
                    self.follow(source)
                finally:
                    self.connected = False
                    source.close()
                    if not self.stop.is_set():
                        self.clear()
        except Exception as error:
            self.error = error
            raise

    def preview_file(self, files):
        """Display a checked A1 publication. Files carry no atomic latch or DMA proof."""
        try:
            _, number, stamp, digest, plane = files.metadata()
            if plane != "A1" or stamp < self.opened_us:
                self.clear()
                return
            key = ("file", number, stamp)
            if self.frame and self.frame[0] == key:
                return
            pixels = viewer.read_private(self.live / "current.bgrx", bus.PIXELS)
            if len(pixels) != bus.PIXELS or hashlib.sha256(pixels).hexdigest() != digest:
                self.clear()
                return
        except (OSError, ValueError):
            self.clear()
            return
        with self.fresh:
            self.file_frames += 1
            self.frame = key, stamp, pixels
            self.fresh.notify_all()

    def clear(self):
        with self.fresh:
            self.frame = None
        self.offsets.clear()

    def follow(self, source):
        following, check, last_latch = 1, 0, None
        while not self.stop.is_set():
            if now_us() >= check:
                # The runner can publish a different inode while we wait on the old futex.
                try:
                    info = bus.published(self.live).stat()
                except (OSError, ValueError):
                    return
                if (info.st_dev, info.st_ino) != source.key:
                    return
                check = now_us() + 250_000
            bell, newest = source.bell(), source.newest()
            if following > newest:
                source.wait(bell, .25)
                continue
            skip = max(0, newest - source.slots + 1 - following)
            self.lost += skip
            following += skip
            meta = source.meta(following)
            following += 1
            if meta is None:
                self.lost += 1
                continue
            # A change in the scan can also ring the bus without a new latch.
            latch = meta["latch"], meta["latch_us"]
            if latch != last_latch and meta["latch"]:
                self.latches += 1
                last_latch = latch
            state = meta["state"]
            if not state or state["blockedMask"] or not state["different"] or state["planeEnables"] != ["A1"]:
                self.inactive += 1
                self.clear()
                self.record(meta)
                continue
            # Copy under the bus sequence guard. Holding a NumPy view after this
            # point lets the next lap of the ring change the picture in the page.
            frame = source.frame(meta["sequence"])
            if frame is None:
                self.lost += 1
                continue
            self.observe(*frame)

    def observe(self, meta, raw):
        plane = np.frombuffer(raw, np.uint8).reshape(HEIGHT, WIDTH, 4)
        area = x, y, w, h = self.presenter.screen.area
        region = plane[y:y + h, x:x + w]
        light = int(region[h // 2 - 20:h // 2 + 20, w // 2 - 40:w // 2 + 40, :3].mean())
        digest = zlib.crc32(np.ascontiguousarray(region))
        verified = bool(meta["proven"] and meta["latch"] and meta["dma_pages"] == bus.PIXELS // bus.PAGE
                        and 0 < meta["latch_us"] <= meta["scanned_us"] <= meta["committed_us"]
                        and not meta["pending"] and not meta["resets"]
                        and meta["target_crc"] == meta["scan_crc"] == zlib.crc32(raw))
        self.verified += verified
        mark = read_mark(plane, area) if self.presenter.screen.marker else None
        sent = self.presenter.sent.get(mark) if mark is not None else None
        if (not verified or not sent or sent.area != area or self.presenter.lock_state.locked
                or not 0 <= meta["latch_us"] - sent.sent_us < 2_500_000):
            sent = None
        if sent:
            # The marker can collide, especially on seek or wrap. Check pixels
            # outside its strip too, allowing for the cluster's bilinear sampling.
            actual = region[:-40:8, ::8, :3].astype(np.int16)
            expected = sent.pixels[:-40:8, ::8, :3]
            if (np.abs(actual - expected).max(axis=2) <= 6).mean() < .9:
                sent = None
        new = sent is not None and sent.raster > self.last_raster
        self.record(meta, True, verified, mark, sent, new, light, digest)
        if new:
            self.last_raster, self.last_match_us = sent.raster, meta["latch_us"]
            self.matched += 1
            self.offsets.append(meta["latch_us"] - sent.due_us)
            if self.sync:
                self.adjust()
            if self.evidence_us and meta["latch_us"] - self.saved_us >= self.evidence_us:
                self.saved_us = meta["latch_us"]
                self.jobs.append(self.writer.submit(self.keep, meta, sent, raw))
        with self.fresh:
            self.frame = len(self.rows), meta["latch_us"], plane
            self.fresh.notify_all()

    def record(self, meta, active=False, verified=False, mark=None, sent=None, new=False, light=-1, digest=0):
        self.rows.append(Latch(meta["sequence"], meta["latch"], meta["tick"], meta["latch_us"], meta["scanned_us"],
                               sent.number if sent else -1, int(new), light, digest, meta["scan_crc"], meta["proven"],
                               meta["changes"], int(active), int(verified), mark if mark is not None else -1,
                               sent.raster if sent else 0, meta["latch_us"] - sent.sent_us if new else None,
                               meta["latch_us"] - sent.due_us if new else None))

    def adjust(self):
        """Move the pictures, never the sound, until they appear when their sound is heard."""
        if len(self.offsets) >= 8:
            step = max(-1500, min(1500, statistics.median(self.offsets) * .08))
            self.presenter.lead_us = int(max(0, min(LEAD_LIMIT, self.presenter.lead_us + step)))

    def keep(self, meta, sent, raw):
        """A1 and the exact source crop referenced by this CSI record, even after a seek."""
        stem = f"a1-{meta['latch']:06}"
        (self.output / f"{stem}.bgrx.zlib").write_bytes(zlib.compress(raw, 1))
        (self.output / f"{stem}-source.bgrx.zlib").write_bytes(zlib.compress(sent.pixels, 1))
        x, y, w, h = sent.area
        actual = np.frombuffer(raw, np.uint8).reshape(HEIGHT, WIDTH, 4)[y:y + h, x:x + w, :3]
        difference = np.abs(actual.astype(np.int16) - sent.pixels[..., :3]).max(axis=2)
        return dict(file=stem, area=sent.area, film_picture=sent.number, due_us=sent.due_us,
                    sent_us=sent.sent_us, raster=sent.raster, source_crc32=zlib.crc32(sent.pixels),
                    crc32=zlib.crc32(raw), pixels=w * h, exact_rgb=int((difference == 0).sum()),
                    within_6_rgb=int((difference <= 6).sum()), **{k: meta[k] for k in (
                        "sequence", "latch", "tick", "latch_us", "scan_crc", "target_crc", "dma_pages", "proven")})

    def offline(self, frame, due, number, state, locked):
        """Save the simulated raster on transitions and at the requested interval, never as A1."""
        sequence, shown, plane = frame
        key = state["generation"], state["muted"], state["paused"], locked, state["mode"]
        if key == self.saved_state and shown - self.saved_us < self.evidence_us:
            return
        self.saved_us, self.saved_state = shown, key
        entry = dict(file=f"offline-{sequence:06}.png", source="SIMULATED", area=self.presenter.screen.area,
                     film_picture=None if locked else number, due_us=due, shown_us=shown, locked=locked,
                     speed_kmh=self.presenter.lock_state.speed, clip=state["clip"], position=state["position"],
                     muted=state["muted"], paused=state["paused"], mode=state["mode"])
        self.jobs.append(self.writer.submit(self.save_png, plane, entry))

    def save_png(self, plane, entry):
        image = Image.frombuffer("RGB", (WIDTH, HEIGHT), plane, "raw", "BGRX")
        image.save(self.output / entry["file"], compress_level=1)
        return dict(entry, rgb_crc32=zlib.crc32(image.tobytes()))

    def finish(self):
        if self.evidence_us:
            self.writer.shutdown()
        return [job.result() for job in self.jobs]

    def offset_ms(self):
        offsets = self.offsets.copy()
        if offsets and now_us() - self.last_match_us < 3_000_000:
            return round(statistics.median(offsets) / 1000, 1)
        return None

    def delay(self, since=0):
        if self.presenter.stream:
            if self.file_frames and not self.attachments:
                return dict(path="file_preview", samples=0)
            rows = self.rows[-400:] if since else self.rows
            return dict(path="csi_to_a1", **distribution(r.latency_us for r in rows if r.new and r.latch_us >= since))
        rows = self.presenter.rows[-400:] if since else self.presenter.rows
        return dict(path="offline_due_to_frame", **distribution(r[4] - r[1] for r in rows if r[4] >= since))


def save(output, presenter, observer, player, args):
    live = presenter.stream is not None
    with (output / ("video-sent.csv" if live else "video-offline.csv")).open("w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["picture", "due_us", "drawn_us", "ready_us", "sent_us" if live else "shown_us",
                         "raster" if live else "sequence", "lead_us"])
        writer.writerows(presenter.rows)
    if live:
        with (output / "video-a1.csv").open("w", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(Latch._fields)
            writer.writerows(observer.rows)
    proofs = observer.finish()
    (output / "video-proofs.json").write_text(json.dumps(proofs, indent=1) + "\n")
    summary = dict(offline=not live, clock="CLOCK_MONOTONIC", dropped=player.dropped, taken=player.taken,
                   starved=player.starved, hardware=player.pictures.hardware, lead_us=presenter.lead_us,
                   pictures=len(presenter.rows), delay=observer.delay(), evidence=len(proofs),
                   bus_lost=observer.lost, late_bands=presenter.stream.late if live else 0)
    if live:
        events = presenter.stream.events
        summary["requested"] = dict(context=args.context, marker=presenter.screen.marker,
                                    playback=any(step.partition(":")[2].split("=")[0] == "play"
                                                 for step in args.script.split(",")))
        summary.update(bus=observer.status(), offset=distribution(r.offset_us for r in observer.rows if r.new),
                       csi=dict(transport="ring" if presenter.stream.ring else "files", packets=len(events),
                                with_raster=sum(bool(e["video_id"]) for e in events), marker=presenter.screen.marker))
    (output / "video-player.json").write_text(json.dumps(summary, indent=1) + "\n")
