#!/usr/bin/env python3
"""Offline GNAV evidence checker. No imports from the run, the bench or the peer.

frameId denotes a producer publication (C03 seq), video_id is the 16-bit pixel
marker, seq is the annotation frame, and frame is an A1 publication. All *_us
times in the ledgers are relative to the host trace origin. mono_ns is absolute.
"""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import gzip
import hashlib
import json
import lzma
import math
import os
from pathlib import Path
import re
import stat
from statistics import median
import struct
import subprocess
import sys
import tempfile
import zlib

import numpy as np
from PIL import Image


CLOCK = "CLOCK_MONOTONIC"
EXTERNAL, FILM, MAP = "LIVI NATIVE", "SIMULATED-FILM", "OPEN-MAP"
WIDTH, HEIGHT, SIZE, BAND = 1920, 720, 1920 * 720 * 4, 1920 * 2 * 4
C04, CLASSIC = (720, 290, 480, 280), (712, 291, 496, 279)
MARK = np.s_[272:288, 896:1024]
AGE_US, MAX_FEED_NS = 2_500_000, 250_000_000
FIXTURES = {
    "a663cce35f64c5e12efcfbf6c249c12af8ed118ac5a2f65001638e2da0f2a2aa": (240, "movie.json"),
    "c10cac11ef43855ed0039b380c46676a0d5dcdcf71685062fc4aabd31efc5c2b": (360, "road-session.json"),
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def uint(value, positive=False):
    return type(value) is int and int(positive) <= value < 2**64


def sha(data):
    return hashlib.sha256(data).hexdigest()


def obj(pairs):
    data = dict(pairs)
    require(len(data) == len(pairs), "Duplicate JSON key")
    return data


def read(path, limit=64 << 20):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, f"Invalid file: {path.name}")
    return path.read_bytes()


def get(path):
    return json.loads(read(path), object_pairs_hook=obj)


def lines(path):
    return [json.loads(line, object_pairs_hook=obj) for line in read(path).splitlines() if line.strip()]


def snapshot(folder):
    result = {}
    for path in folder.iterdir():
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode), f"Non-regular input: {path.name}")
        result[path.name] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return result


def unique(rows, key, label):
    result = {}
    for row in rows:
        k = key(row)
        require(k not in result, f"Duplicate {label}: {k}")
        result[k] = row
    return result


def bitmap(run, stem, digest, crc=None):
    raw_path, packed = run / (stem + ".bgrx"), run / (stem + ".bgrx.zlib")
    require(raw_path.exists() != packed.exists(), f"Missing or ambiguous raster: {stem}")
    if packed.exists():
        decoder = zlib.decompressobj()
        raw = decoder.decompress(read(packed, 2 * SIZE), SIZE + 1)
        require(decoder.eof and not decoder.unused_data, f"Bad zlib stream: {stem}")
    else:
        raw = read(raw_path, SIZE)
    require(len(raw) == SIZE and sha(raw) == digest, f"Size or SHA-256 mismatch: {stem}")
    if crc is not None:
        require(zlib.crc32(raw) == crc, f"CRC32 mismatch: {stem}")
    return np.frombuffer(raw, "<u4").reshape(HEIGHT, WIDTH)


def marker(image):
    # Check every central 4x4 square and the complementary row, ignoring X.
    grid = (image[MARK] & 0xffffff).reshape(2, 8, 16, 8)[:, 2:6, :, 2:6]
    zero, one = (np.all(grid == color, axis=(1, 3)) for color in (0xcd2b25, 0x1fe5d1))
    if (one | zero).all() and (one[0] == zero[1]).all():
        return sum(1 << int(i) for i in np.flatnonzero(one[0])) or None
    return None


def load_fixture(path, run):
    raw = read(path, 30_000_000)
    digest = sha(raw)
    require(digest in FIXTURES, "Unknown fixture. Only the two pinned GNAV test clips are allowed")
    count, name = FIXTURES[digest]
    meta = get(run / name)
    require(meta["source"] == "SIMULATED" and meta.get("clock", meta.get("origin")) == CLOCK
            and meta.get("sha256", meta.get("fixture_sha256")) == digest
            and meta.get("frames", count) == count and meta.get("fps", 30) == 30, "Fixture/run mismatch")
    scale = ["-vf", "scale=640:360:flags=area"] if count == 360 else []
    pixels = subprocess.check_output(
        ["/usr/bin/ffmpeg", "-v", "error", "-protocol_whitelist", "pipe", "-threads", "1",
         "-filter_threads", "1", "-f", "matroska", "-i", "pipe:0", "-map", "0:v:0", "-an",
         *scale, "-pix_fmt", "bgr24", "-threads", "1", "-f", "rawvideo", "pipe:1"],
        input=raw, timeout=90)
    frames = np.frombuffer(pixels, np.uint8).reshape(count, 360, 640, 3)
    # Independent regions from GNAV film.py and verify_strada.py, excluding the marker.
    region = (np.s_[120:240, 475:570], np.s_[300:420, 1115:1210]) if count == 240 else (
        np.s_[120:350:6, 80:560:6], np.s_[300:530:6, 720:1200:6])
    ref = frames[(slice(None), *region[0])].astype(np.uint32) @ np.array([1, 256, 65536], np.uint32)
    return dict(frames=frames, digest=digest, start=meta["start_us"], stop=(meta["stop"] or {}).get("host_us"),
                region=region[1], ref=ref)


def check_film(s, image, fixture):
    n = s["movie_index"]
    t = s["video_host_us"]
    require(uint(n) and uint(s["movie_loop"]), "Invalid movie position")
    if fixture is None:
        return None
    frames = fixture["frames"]
    ordinal = (t - fixture["start"]) * 30 // 1_000_000
    require(ordinal >= 0 and divmod(ordinal, len(frames)) == (s["movie_loop"], n)
            and (fixture["stop"] is None or t < fixture["stop"])
            and zlib.crc32(frames[n]) == s["movie_bgr_crc32"], f"Movie time/CRC mismatch: {s['video_id']}")
    expected = np.zeros_like(image)
    expected.view(np.uint8).reshape(HEIGHT, WIDTH, 4)[180:540, 640:1280, :3] = frames[n]
    # The marker is the only permitted change to the reconstructed canvas.
    colors = np.array([0xcd2b25, 0x1fe5d1], dtype="<u4")
    bits = s["video_id"] >> np.arange(16) & 1
    expected[MARK] = np.repeat(np.repeat(colors[[bits, 1 - bits]], 8, axis=1), 8, axis=0)
    require(np.array_equal(expected, image), f"Rebuilt film differs from CSI: {s['video_id']}")
    return ordinal


def header_key(h):
    fields = ("seq", "mono_ns", "width", "height", "sha256")
    key = tuple(h[k] for k in fields)
    require(all(uint(v, True) for v in key[:4]) and key[2] <= 4096 and key[3] <= 4096
            and key[2] * key[3] <= 4096 * 2160 and re.fullmatch("[a-f0-9]{64}", key[4])
            and h["source"] == EXTERNAL and h["format"] == "BGRX"
            and ("frameId" not in h or (uint(h["frameId"], True) and h["frameId"] == key[0])),
            "Invalid producer header")
    return key


def producer(path):
    """C03 stdout has ready/stopped. Per-publication headers are optional."""
    if not path:
        return {}, {}, None
    events = lines(path)
    require(events and events[0].get("event") == "ready", "Missing producer ready")
    ready = events[0]
    require(uint(ready["width"], True) and uint(ready["height"], True), "Bad producer dimensions")
    stopped = None
    headers: dict[int, tuple[int, int, int, int, str]] = {}
    for item in events[1:]:
        require(stopped is None, "Events after producer stop")
        if item.get("event") == "stopped":
            stopped = {k: item[k] for k in ("published", "expired", "unchanged", "late")}
            require(all(uint(v) for v in stopped.values()), "Invalid producer totals")
        else:
            require(item.get("event", "frame") == "frame", "Unexpected producer event")
            key = header_key(item)
            require(key[2:4] == (ready["width"], ready["height"]) and key[0] == len(headers) + 1
                    and (not headers or key[1] > headers[key[0]-1][1]),
                    "Non-sequential producer log")
            headers[key[0]] = key
    if stopped and headers:
        require(len(headers) == stopped["published"], "Producer log count mismatch")
    return ready, headers, stopped


def fit(w, h, box=C04):
    x, y, width, height = box
    scale = min(width / w, height / h)
    w, h = max(1, round(w * scale)), max(1, round(h * scale))
    return [x + (width - w) // 2, y + (height - h) // 2, w, h]


def check_external(s, previous, image, archive, producer_info, box=C04, *, excluded=False):
    ready, headers, totals = producer_info
    key = header_key(dict(seq=s["livi_seq"], mono_ns=s["livi_mono_ns"], width=s["livi_width"],
                          height=s["livi_height"], sha256=s["livi_sha256"], source=s["video_source"],
                          format=s["video_format"]))
    seq, ns, w, h, digest = key
    if "frameId" in s:
        require(uint(s["frameId"], True) and s["frameId"] == seq, "Conflicting frameId")
    require((not ready or (ready["width"], ready["height"]) == (w, h))
            and (not totals or seq <= totals["published"])
            and (not headers or headers.get(seq) == key), f"Producer log mismatch: {seq}")
    repeat = key == previous
    require(s["livi_status"] == ("repeat" if repeat else "ok")
            and (not previous or repeat or (seq > previous[0] and ns > previous[1])),
            f"Regressing or mislabeled external frame: {seq}")
    dt, work, reading, vehicle = (s[k] for k in ("livi_dt_ns", "livi_work_ns", "livi_read_ns", "livi_vehicle_us"))
    require(all(uint(v) for v in (dt, work, reading, vehicle)) and reading <= work
            and ns // 1000 == s["video_host_us"] and (ns + dt) // 1000 == s["host_us"]
            and dt <= MAX_FEED_NS and 0 <= s["sent_us"] * 1000 - ns
            and (excluded or s["sent_us"] * 1000 - ns <= MAX_FEED_NS)
            and 0 <= s["host_us"] - vehicle <= 1_000_000 and s["host_us"] <= s["sent_us"],
            f"Invalid capture/offer/vehicle timing: {seq}")
    x, y, tw, th = fit(w, h, box)
    require(s["livi_xywh"] == [x, y, tw, th], f"Wrong source geometry: {seq}")
    tile = image[crop(box)].copy()
    require(not (tile & 0xff000000).any(), f"Nonzero external X channel: {seq}")
    tile[crop(s["livi_xywh"], box)] = 0
    require(not tile.any(), f"Nonzero letterbox: {seq}")
    original = archive / f"{seq}.bin" if archive else None
    if not original or not original.exists():
        return key, False
    raw = read(original, 4096 + 4 * w * h)
    line, sep, body = raw.partition(b"\n")
    require(sep and len(line) < 4096 and b"\r" not in line
            and archived_key(line) == key
            and len(body) == 4 * w * h and sha(body) == digest, f"Archived producer frame mismatch: {seq}")
    source = Image.frombytes("RGB", (w, h), body, "raw", "BGRX")
    pixels = source.resize((tw, th), Image.Resampling.BILINEAR).tobytes("raw", "BGRX")
    require(image[y:y+th, x:x+tw].tobytes() == pixels, f"Scaled source differs from CSI: {seq}")
    return key, not excluded


def archived_key(line):
    header = json.loads(line.decode("ascii"), object_pairs_hook=obj)
    require(header.keys() == {"seq", "mono_ns", "width", "height", "sha256", "format", "source"},
            "Unexpected fields in C03 frame")
    return header_key(header)


LEFT = (502, 314, 416, 234)
# L9824 showed a one-level change at x=502 on the inner edge of the small dial.
INSET = (506, 314, 416, 234)
COMPACT = {"view_left": LEFT, "view_inset": INSET}
PROFILES = {"classic": CLASSIC, "c04": C04, **COMPACT}
LEGACY_VIEW = "d96fdbab9f2b1743242a0959cd4e736d7e390c8275867bff9e9d807d21794fce"
MODULES = {
    LEGACY_VIEW: "classic",
    "ceeca02b2f15d0d48cbf1762f504013a28575062df337387d1c9ec09914f8213": "classic",
    "07046062858f6835f3a92997871d73ed1ac47d3b59d4b0a24c3145f679e263af": "view_left",
    "45c863c5fdb05ce58ee97931a853ca9242737e83dd215b0628836007fc91b1ed": "view_inset",
    "d791202cf9e6f00bf2e306f13f7e60131fea287ee52e76d76fc9f02562a57cc1": "classic",
    "80aa701d30b41788d043c96eed60172116f9340d550ac695e61a18884d78334b": "classic",
    "bc737fab4f4941be05d8fdad02b9dd2503206b11b4f58d0ed1923a9ff7acd989": "classic",
    "4fb7d09fdf4dcfbf4749f47dee730da0346bddc1528d97fc6d586d067eb15869": "classic",
    "b60b76b27318b9e454a2fe312b6bf5687d62f5129078c61c70a573ace1156421": "c04",
}
# The union is used for storage only. Never count its pixels as a third ROI.
UNION = (502, 290, 706, 280)


def compact_profile(spec):
    if "compact_xywh" not in spec:
        return None
    for key, box in COMPACT.items():
        if spec["compact_xywh"] == list(box):
            return key
    raise ValueError("Unexpected Compact coordinates")


def adapter_bytes(compact):
    source = read(Path(__file__).with_name("livi_frame.py"))
    if compact:
        anchor = b"COMPACT_ROI = ROI  #"
        require(source.count(anchor) == 1, "Unknown Compact adapter")
        x, y, w, h = COMPACT[compact]
        source = source.replace(anchor, f"COMPACT_ROI = {(x, y, x + w, y + h)}  #".encode())
    require(MODULES.get(sha(source)) == (compact or "classic"), "Unexpected CSI adapter digest")
    return source


def active_box(box, source):
    if box in COMPACT.values():
        phase = source["livi_vehicle_seq"]
        require(uint(phase) and phase in (0, 1), "Unexpected Compact phase")
        return box if phase else CLASSIC
    return box


def sampling_grid(run):
    """Derive interpolation from this run's draw calls, without looking at an A1 image."""
    from lab import sampling
    w, scale, costs, pipeline = sampling.pipeline(run)
    x, y, width, height = UNION
    grid, stats = sampling.geometry(w, scale, True, costs, bounds=(x, y, x + width, y + height))
    require(stats["matching_cost_samples"] == pipeline["active_samples"] > 0, "Inconsistent pixel geometry")
    return grid, dict(pipeline=pipeline, geometry=stats, bounds_xywh=list(UNION))


def sampled_rgb(image, grid):
    from lab import sampling
    raster = image.view(np.uint8).reshape(HEIGHT, WIDTH, 4)[:, :, :3]
    color = sampling.quantize(sampling.filtered(raster, grid)[0], True)
    out = np.zeros(color.shape[:2], dtype="<u4")
    out.view(np.uint8).reshape(*out.shape, 4)[:, :, :3] = color
    return out


def crop(rect, relative_to=(0, 0)):
    x, y, w, h = rect
    x, y = x-relative_to[0], y-relative_to[1]
    return np.s_[y:y+h, x:x+w]


def profile(requested, code, sources):
    module = code.get("lab/livi_frame.py")
    known = MODULES.get(module)
    compatible = {known} if known else {"classic", "c04"}
    external = [s for s in sources if s.get("video_id") and s.get("video_source") == EXTERNAL]
    for s in external:
        w, h = s["livi_width"], s["livi_height"]
        require(uint(w, True) and uint(h, True), "Invalid C03 dimensions")
        compatible = {k for k in compatible if fit(w, h, active_box(PROFILES[k], s)) == s["livi_xywh"]}
    if requested == "auto":
        if not external and not known:
            return None
        require(len(compatible) == 1, "Ambiguous or mixed external ROI. Check --roi and the recorded module")
        return next(iter(compatible))
    require(requested in compatible, "Requested ROI conflicts with the recorded module or offers")
    return requested


def offered_snapshot(archive, sources):
    """Only stat exact, offered <seq>.bin paths. Never enumerate the producer spool."""
    result: dict[int, tuple[int, int, int, int] | None] = {}
    if archive is None:
        return result
    require(archive.is_dir(), "Missing C03 archive directory")
    for s in sources:
        if not s.get("video_id") or s.get("video_source") != EXTERNAL:
            continue
        seq = s["livi_seq"]
        require(uint(seq, True), "Invalid offered seq")
        if seq in result:
            continue
        try:
            info = (archive / f"{seq}.bin").lstat()
        except FileNotFoundError:
            result[seq] = None
            continue
        require(stat.S_ISREG(info.st_mode), f"Invalid archived frame: {seq}")
        result[seq] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return result


def late_offers(sources):
    """Pre-scan to exclude even an earlier, timely reuse of a later rejected frameId."""
    errors = []
    for s in sources:
        if s.get("video_source") != EXTERNAL:
            continue
        age = s["sent_us"] * 1000 - s["livi_mono_ns"]
        if age > MAX_FEED_NS:
            errors.append(dict(error="sent_us_over_250ms", frameId=s["livi_seq"], video_id=s["video_id"],
                               seq=s["frame"], livi_status=s["livi_status"], mono_ns=s["livi_mono_ns"],
                               absolute_sent_us=s["sent_us"], dt_ns=s["livi_dt_ns"], sent_age_ns=age,
                               limit_ns=MAX_FEED_NS, excess_ns=age-MAX_FEED_NS))
    return errors


def verify_bands(run, sources):
    """Recompute both sides of the annotation channel, including offers without video."""
    with gzip.open(run / "cluster-bands.rgbx.gz", "rb") as stream:
        for s in sources:
            frame, raw = stream.read(4), stream.read(BAND)
            require(frame == struct.pack("<I", s["frame"]) and len(raw) == BAND
                    and not any(raw[3::4]) and sha(raw) == s["sha256"]
                    and zlib.crc32(raw) == s["crc32"] and (raw[4], raw[2004]) == (s["hmi_counter"], s["dm_counter"]),
                    f"RGBX band mismatch: {s['frame']}")
            swapped = bytearray(raw)
            swapped[0::4], swapped[2::4] = raw[2::4], raw[0::4]
            require(zlib.crc32(swapped) == s["bgrx_crc32"], f"BGRX band mismatch: {s['frame']}")
            if s["video_id"]:
                text = bytes(v for j, v in enumerate(raw[:400]) if j % 4 != 3)
                require(text[11:].split(b"|")[1] == b"16-0-0-16-1-2-0-0-0-0", "Unexpected NAVI layout")
        require(not stream.read(1), "Unreferenced annotation data")


def replay(events, sources, records, origin):
    """Follow cookie generations through the IPU queue. A reused address is not an identity."""
    by_n = unique(records, lambda r: r["n"], "capture n")
    unique((r for r in records if r.get("seq")), lambda r: r["seq"], "capture seq")
    transfers: dict[int, dict] = {}
    slots: dict[int, dict] = {}
    latest: dict[int, dict] = {}
    buffers: dict[int, dict] = {}
    mapping: dict[int, int] = {}
    textures: dict[int, dict] = {}
    uploads: dict[int, dict] = {}
    head = pending = current = start = None
    decoder = ("video.dm", "video.dm.counter", "video.hmi.counter", "video.hmi")
    rejected = []
    previous = 0
    for e in events:
        k, us = e["name"], e["us"]
        if k == "csi.start":
            require(e["after"] == len(transfers), "START count mismatch")
            start = us
            # A queued slot can outlive a generation. Its old cookie must not be reattached.
            latest, buffers, mapping, textures, uploads = {}, {}, {}, {}, {}
            head = pending = current = None
        elif k == "csi.dma":
            seq, cookie = e["seq"], e["cookie"]
            require(uint(seq, True) and previous < seq <= len(sources) and e["frame"] == e["n"] == len(transfers)+1,
                    f"Duplicate, regressing or unknown DMA seq: {seq}")
            s = sources[seq-1]
            vid = s["video_id"]
            require(start is not None and origin+start <= s["host_us"] <= s["sent_us"] <= origin+us
                    and origin+us - s["host_us"] <= AGE_US and cookie and e["iova"]
                    and e["bytes"] == SIZE+BAND and e["bgrx"] == 1 and not e["faults"] and not e["invalid"]
                    and (e["band"], e["dma_crc"]) == (s["crc32"], s["bgrx_crc32"])
                    and (e["video_id"], e["video_crc"], e["video_bytes"]) ==
                    (vid, s["video_crc32"], SIZE if vid else 0), f"Invalid DMA: {seq}")
            previous = seq
            if cookie in mapping:
                buffers.pop(mapping[cookie], None)
            latest[cookie] = transfers[seq] = dict(seq=seq, dma_frame=e["frame"], dma_us=us, cookie=cookie,
                                                  fresh=bool(vid and s["video_host_us"] >= origin+start))
        elif k == "ipu.buffer.enqueue":
            slot = e["rcx"] + 256 + e["rsi"]
            require(slot not in slots and e["rsi"] in range(0, 48, 8), "Bad IPU queue slot")
            slots[slot] = latest[e["r13"]]
        elif k == "ipu.buffer.head":
            head = slots.pop(e["address"], None)
            require(e["value"] == (head["cookie"] if head else 0), "IPU head mismatch")
        elif k == "ipu.get.result":
            require(e["rax"] == (head["cookie"] if head else 0), "IPU dequeue mismatch")
            if head:
                require(pending is None, "Overlapping IPU dequeues")
                pending = head if latest.pop(e["rax"], None) is head else None
            head = None
        elif k == "ipu.frame":
            current, pending = pending, None
            va = e["rsi"]
            buffers.pop(va, None)
            if not current:
                rejected.append(e["n"])
                continue
            seq, cookie = current["seq"], current["cookie"]
            r = by_n[e["n"]]
            require(va and (e["rdx"], e["r8"]) == (722, 7680) and mapping.setdefault(cookie, va) == va
                    and (r["seq"], r["cookie"], r["va"], r["us"], r["dma_us"]) ==
                    (seq, cookie, va, us, current["dma_us"]), f"IPU frame disagreement: {seq}")
            current.update(n=e["n"], va=va, dequeue_us=us, decoded=0)
            buffers[va] = current
        elif k in decoder and current:
            s = sources[current["seq"]-1]
            r = by_n[current["n"]]
            i = current["decoded"]
            require(i < 4 and k == decoder[i] and e["rax"] == r[k] ==
                    (1, s["dm_counter"], s["hmi_counter"], 1)[i], f"DM/HMI disagreement: {current['seq']}")
            current["decoded"] += 1
            if k == "video.hmi":
                require(r["last_us"] == us and r["bands_valid"] is True and buffers.get(current["va"]) is current
                        and r.get("video_id", 0) == s["video_id"] and r.get("video_crc", 0) == s["video_crc32"]
                        and r.get("fresh", False) is current["fresh"], f"Band record mismatch: {current['seq']}")
                current["bands_us"] = us
        elif k == "lvds.raster" and current:
            if (e["rsi"], e["rdx"], e["r8"], e["r9"]) == (current["va"], current["cookie"], 1920, 722):
                current["raster_us"] = us
        elif k == "lvds.texture":
            row = buffers.get(e["rdx"])
            textures.pop(e["rsp"], None)
            if row and "raster_us" in row and (e["r11"], e["r9"]) == (0x11f6323, 1920):
                textures[e["rsp"]] = row
                row["texture_us"] = us
        elif k == "lvds.upload":
            row = textures.get(e["rsp"] + 0x70)
            uploads.pop(e["rsp"], None)
            if (row and buffers.get(e["r12"]) is row
                    and (e["r8"], e["r9"], e["rax"], e["r11"]) == (1920, 722, 0x1401, 0x17c3200)):
                uploads[e["rsp"]] = row
                row["upload_us"] = us
        elif k == "lvds.upload.return":
            row = uploads.pop(e["rsp"], None)
            if row and buffers.get(e["r12"]) is row:
                row["upload_return_us"] = us
        elif k == "lvds.texture.result":
            row = textures.pop(e["rsp"], None)
            if (row and "bands_us" in row and buffers.get(row["va"]) is row and e["rax"] & 255 == 1
                    and row.get("upload_return_us", -1) >= row["texture_us"]):
                require("wrapper_us" not in row, f"Duplicate wrapper: {row['seq']}")
                row["wrapper_us"] = us

    stages = ("dma_us", "dequeue_us", "raster_us", "texture_us", "upload_us", "upload_return_us", "wrapper_us")
    for seq, row in transfers.items():
        if not sources[seq-1]["video_id"] or "n" not in row:
            continue
        r = by_n[row["n"]]
        times = [row.get(k) for k in stages]
        measured = [t for t in times if t is not None]
        require(times[:len(measured)] == sorted(measured)
                and all(row.get(k) == r.get(k) for k in stages if k != "dequeue_us")
                and ("wrapper_us" in row) == (r.get("wrapper_result") == 1), f"Texture path mismatch: {seq}")
    return transfers, rejected


def navi_state(run, events, origin, view=None):
    expected = {"cluster.context": 16, "fade.mode.dest": 6, "fade.tab.dest": 6,
                "main.connected.set": 1, "lvds.defect.set": 0, "anno.match": 1, "anno.context": (16, 16),
                "anno.skin": 0, "anno.received.skin": 0, "navi.fsg.write": 0, "navi.fsg.read": 0,
                "sync.display": 16}
    changes = defaultdict(list)
    for e in events:
        k = e["name"]
        if k in expected:
            value = (e["rax"], e["r12"]) if k == "anno.context" else e.get("value", e.get("rsi"))
            changes[k].append((e["us"], value))
    for e in lines(run / "mmi-peer.jsonl"):
        if e["event"] == "id2":
            data = bytes.fromhex(e["value"])
            require(len(data) == 8, "Short ID2")
            changes["id2"].append((e["host_us"]-origin, data))

    def classic(data):
        return data[:3] == b"\x03\x10\x08" and bool(data[6] & 2)

    first = next((t for t, data in changes["id2"] if classic(data)), None)
    sync = next((t for t, value in changes["sync.display"] if value == 16), None)

    def valid(t, phase=None):
        last = next(((at, data) for at, data in reversed(changes["id2"]) if at <= t), None)
        if last is None:
            return False
        at, data = last
        if view is None:
            if not classic(data):
                return False
        else:
            # Only the verified, stationary VIEW contract authorizes the Compact ID2.
            # The bare map confirms Compact before it is safe to release LIVI.
            compact = origin + t >= view["compact_id2_us"]
            if phase is not None and (phase != int(compact) or
                                      (phase and origin + t < view["compact_release_us"])):
                return False
            expected_id2 = "03 10 28 14 00 00 0e 00" if compact else "03 10 08 14 00 00 0e 00"
            if data != bytes.fromhex(expected_id2) or t - at > 4_000_000:
                return False
            if compact and origin + at <= view["ack_seen_us"]:
                return False
        return all(next((value for at, value in reversed(changes[k]) if at <= t), None) == wanted
                   for k, wanted in expected.items())

    return first, sync, valid


def confirmations(run, pubs):
    rec = get(run / "recording.json")
    checks = read(run / "plane-confirmations.json")
    archive = json.loads(checks, object_pairs_hook=obj)
    require(rec["confirm_plane"] is True and rec["plane"] == "A1" and rec["format"] == "BGRX"
            and (rec["width"], rec["height"]) == (WIDTH, HEIGHT)
            and sha(checks) == rec["plane_confirmations"]["sha256"] and archive["run"] == run.name
            and archive["clock"] == CLOCK and archive["version"] == 1
            and rec["publications"] == len(archive["samples"]) == len(pubs), "Invalid A1 confirmations")
    planes = get(run / "planes.json")
    times = [t for t, _ in planes]
    require(all(a < b for a, b in zip(times, times[1:])), "Unordered plane samples")
    previous_us = previous_frame = -1
    for q, item in zip(pubs, archive["samples"], strict=True):
        t, state, frame = q["plane_sample_us"], item["state"], q["frame"]
        i = bisect_right(times, t)
        require(previous_us < t == item["start_us"] <= item["stop_us"] <= q["monotonic_us"] <= q["host_us"]
                and previous_frame < frame == state["frame"] and 0 < q["different"] == state["different"] < SIZE//4
                and q["plane"] == "A1" and q["category"] == "HYBRID" and state["planeEnables"] == ["A1"]
                and state["blockedMask"] == 0 and state["mode"] == "pixels"
                and all(item[k] == q[k] for k in ("sha256", "monotonic_us", "host_us"))
                and i and (rec.get("live_bus") or i == len(times) or times[i] > q["host_us"]),
                f"Bad A1 publication: {frame}")
        prior_t, prior = planes[i-1]
        require(prior["frame"] <= frame and ((prior_t != t and prior["frame"] != frame) or prior == state),
                f"Conflicting plane state: {frame}")
        previous_us, previous_frame = q["host_us"], frame
    return rec


def planes(run, events, pubs, origin, end, fixture, excluded_markers=(), *, view=None, phases=None):
    """Read each distinct saved plane once. Never infer a marker from a nearby upload."""
    first, sync, navi = navi_state(run, events, origin, view)
    present = [e for e in events if e["name"] == "gpu.present"]
    proof = unique((e for e in events if e["name"] == "gpu.proof"),
                   lambda e: (e["frame"], e["tick"]), "GPU proof")
    times = [e["us"] for e in present]
    frames = [e["frame"] for e in present]
    require(all(a < b for values in (times, frames, [e["latch"] for e in present])
                for a, b in zip(values, values[1:])), "Unordered GPU presentation")
    saved, samples = {}, []
    for q in pubs:
        frame, digest = q["frame"], q["sha256"]
        stem = f"live-{frame:06}"
        if any((run / (stem + ext)).exists() for ext in (".bgrx", ".bgrx.zlib")):
            image = bitmap(run, stem, digest)
            saved[digest] = dict(file=stem, crc=zlib.crc32(image), marker=marker(image))
            if saved[digest]["marker"] in excluded_markers:
                continue
            saved[digest]["roi"] = image[crop(UNION)] & 0xffffff
            if fixture:
                region = image[fixture["region"]] & 0xffffff
                saved[digest]["scores"] = (region == fixture["ref"]).sum(axis=(1, 2))
    for index, q in enumerate(pubs):
        digest, frame = q["sha256"], q["frame"]
        t, stamp, host = (q[k] - origin for k in ("plane_sample_us", "monotonic_us", "host_us"))
        row = dict(index=index, frame=frame, sample_us=t, stamp_us=stamp, published_us=host, a1_sha256=digest,
                   chain="unclassified", gnav_full=False, end_to_end=False, reason="no_marker", frameId=None)
        samples.append(row)
        pixels = saved.get(digest)
        if not pixels:
            row["reason"] = "missing_A1_raster"
            continue
        row.update(a1_file=pixels["file"], a1_crc32=pixels["crc"], marker=pixels["marker"])
        if not row["marker"] or row["marker"] in excluded_markers:
            continue
        i = bisect_right(times, t)
        j = bisect_right(frames, frame)
        if not min(i, j):
            row["reason"] = "no_preceding_latch"
            continue
        # The original GNAV check uses the last latch satisfying both upper bounds.
        p = present[min(i, j)-1]
        k = proof.get((p["frame"], p["tick"]))
        at = p["us"]
        row.update(candidate_latch=p["latch"], candidate_frame=p["frame"], tick=p["tick"], candidate_us=at)
        if not (k and k["valid"] is True and k["dma"] == "1350/1350" and k["us"] == at
                and k["scan"] == k["target"] == pixels["crc"]):
            row["reason"] = "missing_or_wrong_GPU_proof"
        elif not (first is not None and first <= at <= t <= end and t-at <= AGE_US):
            row["reason"] = "stale_or_outside_observation"
        elif not navi(at, phases.get(row["marker"]) if phases else None):
            row["reason"] = "NAVI_state"
        else:
            row["gnav_latch"] = True
            if i != j or t <= at or q["different"] != p["different"]:
                row["reason"] = "latch_frame_or_sample_conflict"
            elif i < len(times) and host >= times[i]:
                row["reason"] = "published_after_next_latch"
            elif host > end or host-at > AGE_US:
                row["reason"] = "late_publication"
            elif not (k["clock_source"] == "matching_latch" and k["ggtt"] == p["live"]
                      and 0 < k["draws"] <= p["draws"] and k["pending"] == k["resets"] ==
                      p["pending"] == p["resets"] == 0):
                row["reason"] = "GPU_state"
            else:
                row["reason"] = None
    return saved, samples, first, sync


def annotate(sample, pixels, offer, sync, end):
    """Compare RGB in both the GNAV ROI and the actual image, excluding letterboxing."""
    sample.update(video_id=offer["video_id"], seq=offer["seq"], source=offer["source"],
                  frameId=offer["frameId"], source_pixels_checked=offer["source_pixels_checked"])
    if "exclusion" in offer:
        sample["reason"] = sample["exclusion"] = offer["exclusion"]
        return
    for key in ("mono_ns", "source_us", "offer_us", "sent_us", "dma_frame", "dma_us", "raster_us",
                "texture_us", "upload_us", "upload_return_us", "wrapper_us"):
        if key in offer:
            sample[key] = offer[key]
    if "movie_index" in offer:
        n = offer["movie_index"]
        sample.update(movie_index=n, movie_loop=offer["movie_loop"], movie_ordinal=offer["movie_ordinal"])
        if "scores" in pixels:
            scores = pixels["scores"]
            best, rival = int(scores[n]), int(np.delete(scores, n).max())
            sample.update(fixture_exact=best, best_other=rival, fixture_unique=best > rival)
    t = sample["sample_us"]
    if not (offer.get("dma_us", end+1) <= t <= end):
        sample["reason"] = "no_timely_DMA"
        return
    if "roi_exact" not in pixels:
        sample["reason"] = "missing_CSI_raster"
        return
    sample.update(roi_exact=pixels["roi_exact"], roi_pixels=pixels["roi_pixels"],
                  gnav_roi_exact=pixels["gnav_roi_exact"], active_exact=pixels["active_exact"],
                  active_pixels=pixels["active_pixels"], offer_to_sample_us=t-offer["offer_us"],
                  source_to_sample_us=t-offer["source_us"])
    if "direct_roi_exact" in pixels:
        sample["direct_roi_exact"] = pixels["direct_roi_exact"]
        sample["direct_active_exact"] = pixels["direct_active_exact"]
        if pixels["roi_exact"] != pixels["roi_pixels"] or pixels["active_exact"] != pixels["active_pixels"]:
            sample["reason"] = "filtered_RGB_mismatch"
            return
    if "xywh" in offer:
        rival = pixels.get("rival")
        sample.update(rival_video_id=rival[1] if rival else None, best_other=rival[0] if rival else None,
                      content_unique=pixels["active_exact"] > rival[0] if rival else None)
    if pixels["roi_exact"] * 5 < pixels["roi_pixels"] * 4 or pixels["active_exact"] * 5 < pixels["active_pixels"] * 4:
        sample["reason"] = "RGB_below_80_percent"
        return
    sample["chain"] = "wire+pixels"
    if not (sync is not None and sync <= offer["dma_us"] and offer.get("fresh") and "wrapper_us" in offer):
        sample["reason"] = "missing_fresh_wrapper"
    elif "candidate_us" in sample and not 0 <= sample["candidate_us"]-offer["wrapper_us"] <= AGE_US:
        sample["reason"] = "wrapper_after_or_too_far_from_latch"
    elif sample.get("gnav_latch"):
        sample["gnav_full"] = pixels["gnav_roi_exact"] * 5 >= 480 * 280 * 4
        if sample["reason"] is None:
            sample.update(chain="full", latch=sample["candidate_latch"], latch_us=sample["candidate_us"],
                          source_to_latch_us=sample["candidate_us"]-offer["source_us"])
    sample["end_to_end"] = (sample["chain"] == "full" and offer["source_pixels_checked"]
                            and sample.get("fixture_unique", True) and sample.get("content_unique") is not False)


def offers(run, sources, transfers, saved, origin, end, fixture, archive, producer_info, external_box=C04,
           exclusions=None, view_sequences=None, grid=None):
    exclusions = exclusions or {}
    by_marker = defaultdict(list)
    for pixels in saved.values():
        if pixels["marker"] and pixels["marker"] not in exclusions:
            by_marker[pixels["marker"]].append(pixels)
    external_samples = [(s, pixels) for s in sources if s.get("video_source") == EXTERNAL
                        for pixels in by_marker[s["video_id"]]]
    rows: dict[int, dict] = {}
    previous = None
    rendered: dict[tuple[tuple, tuple], str] = {}
    checked_ids: dict[int, bool] = {}
    for s in sources:
        vid, seq = s["video_id"], s["frame"]
        if not vid:
            continue
        kind = s["video_source"]
        require(kind in (MAP, FILM, EXTERNAL) and 1 <= vid <= 65535 and s["video_frame"] == seq
                and s["video_format"] == "BGRX" and s["context"] == 16
                and (s["video_width"], s["video_height"]) == (WIDTH, HEIGHT)
                and uint(s["video_host_us"], True) and s["video_host_us"] <= s["host_us"],
                f"Invalid offer: {seq}")
        row = dict(video_id=vid, seq=seq, source=kind, frameId=None, source_pixels_checked=False,
                   source_us=s["video_host_us"]-origin, offer_us=s["host_us"]-origin,
                   sent_us=s["sent_us"]-origin, csi_sha256=s["video_sha256"], csi_crc32=s["video_crc32"],
                   band_crc32=s["crc32"], band_bgrx_crc32=s["bgrx_crc32"], in_window=s["sent_us"] <= origin+end)
        rows[vid] = row
        if seq in transfers and vid not in exclusions:
            row.update({k: v for k, v in transfers[seq].items() if k not in ("decoded", "va")})
        if "livi_status" in s:
            row["livi_status"] = s["livi_status"]
        if kind != EXTERNAL:
            require("livi_seq" not in s and s.get("livi_status") not in ("ok", "repeat"),
                    f"Ambiguous source: {vid}")
        image = bitmap(run, f"csi-{vid:04}", s["video_sha256"], s["video_crc32"])
        require(marker(image) == vid, f"Bad CSI marker: {vid}")
        box = active_box(external_box, s) if kind == EXTERNAL else C04
        roi = image[crop(UNION)] & 0xffffff
        row["roi_sha256"] = sha(roi[crop(box, UNION)].tobytes())
        if kind == FILM:
            ordinal = check_film(s, image, fixture)
            row.update(movie_loop=s["movie_loop"], movie_index=s["movie_index"], movie_ordinal=ordinal,
                       movie_bgr_crc32=s["movie_bgr_crc32"], source_pixels_checked=ordinal is not None)
        elif kind == EXTERNAL:
            # Keep checking each repeated offer, but read its immutable source just once.
            frame_id = s["livi_seq"]
            original = None if frame_id in checked_ids else archive
            previous, checked = check_external(s, previous, image, original, producer_info, box,
                                               excluded=vid in exclusions)
            checked = checked_ids.setdefault(frame_id, checked)
            expected_seq = 0 if view_sequences is None else view_sequences[vid]
            require(uint(s["livi_speed_kmh"]) and s["livi_speed_kmh"] == 0
                    and uint(s["livi_vehicle_seq"]) and s["livi_vehicle_seq"] == expected_seq
                    and uint(s["livi_map_host_us"], True) and s["livi_map_host_us"] <= s["host_us"]
                    and re.fullmatch("[0-9a-f]{64}", s["livi_map_sha256"])
                    and rendered.setdefault((box, previous[2:]), row["roi_sha256"]) == row["roi_sha256"],
                    f"Inconsistent C04 source or simulator state: {vid}")
            row.update(frameId=previous[0], mono_ns=previous[1], source_sha256=previous[4],
                       source_pixels_checked=checked and vid not in exclusions, xywh=s["livi_xywh"],
                       dt_ns=s["livi_dt_ns"], sent_age_ns=s["sent_us"]*1000-previous[1],
                       width=previous[2], height=previous[3], vehicle_us=s["livi_vehicle_us"]-origin,
                       map_sha256=s["livi_map_sha256"], map_us=s["livi_map_host_us"]-origin)
            if vid in exclusions:
                row["exclusion"] = exclusions[vid]
                del row["roi_sha256"]
                continue
        # Compare rivals in the same color space. Keep the unfiltered counts for audit.
        original_roi = roi
        if grid is not None:
            roi = sampled_rgb(image, grid)
        # A mostly static screen can clear 80% even with the wrong source. Compare
        # against all other offered identities and the map in the same active box.
        for expected, pixels in external_samples:
            if expected["livi_seq"] == row["frameId"]:
                continue
            active = crop(expected["livi_xywh"], UNION)
            score = int(np.count_nonzero(roi[active] == pixels["roi"][active]))
            if score > pixels.get("rival", (-1,))[0]:
                pixels["rival"] = (score, vid)
        for pixels in by_marker[vid]:
            same = (pixels["roi"] == original_roi)
            active = row.get("xywh", box)
            if grid is not None and kind == EXTERNAL:
                pixels.update(direct_roi_exact=int(same[crop(box, UNION)].sum()),
                              direct_active_exact=int(same[crop(active, UNION)].sum()))
                same = (pixels["roi"] == roi)
            pixels.update(roi_exact=int(same[crop(box, UNION)].sum()), roi_pixels=box[2]*box[3],
                          gnav_roi_exact=int(same[crop(C04, UNION)].sum()), active_pixels=active[2]*active[3],
                          active_exact=int(same[crop(active, UNION)].sum()))
    return rows


def account(rows, samples):
    """Keep the per-offer terminal observation separate from physical drop causes."""
    for r in rows.values():
        r.update(full_samples=0, wire_only_samples=0, end_to_end_samples=0)
    for a in samples:
        if a["chain"] == "unclassified":
            continue
        r = rows[a["video_id"]]
        r.setdefault("first_sample_us", a["sample_us"])
        if a["chain"] == "full":
            r["full_samples"] += 1
            r["end_to_end_samples"] += int(a["end_to_end"])
            r.setdefault("first_latch_us", a["latch_us"])
            r.setdefault("first_latch", a["latch"])
        else:
            r["wire_only_samples"] += 1
    for r in rows.values():
        if "exclusion" in r:
            r["last_evidence"] = "excluded"
            continue
        r["last_evidence"] = next((name for key, name in (
            ("first_latch", "full"), ("first_sample_us", "wire+pixels"), ("wrapper_us", "wrapper"),
            ("upload_return_us", "upload_return"), ("upload_us", "upload"), ("texture_us", "texture"),
            ("raster_us", "raster"), ("dma_us", "DMA")) if key in r),
            "CSI" if r["in_window"] else "after_end")


def distribution(values):
    if not values:
        return None
    values = sorted(values)
    return dict(n=len(values), min=values[0], median=median(values),
                p95=values[math.ceil(.95*len(values))-1], max=values[-1])


def summarize(kind, rows, samples):
    raw = [r for r in rows.values() if r["source"] == kind]
    sent = [r for r in raw if "exclusion" not in r]
    window = [r for r in sent if r["in_window"]]
    observed = [a for a in samples if a.get("source") == kind and a["chain"] != "unclassified"]
    full = [a for a in observed if a["chain"] == "full"]
    unique_full: dict[int, dict] = {}
    for a in full:
        unique_full.setdefault(a["video_id"], a)
    ids = {a["video_id"] for a in observed}
    latches = {a["latch"] for a in full}
    stages = ("dma_us", "raster_us", "texture_us", "upload_us", "upload_return_us", "wrapper_us")
    counts = {key[:-3]: sum(key in r for r in window) for key in stages}
    changes = sum(a["video_id"] != b["video_id"] and a["index"]+1 == b["index"]
                  for a, b in zip(observed, observed[1:]))
    span = observed[-1]["sample_us"]-observed[0]["sample_us"] if observed else 0
    report = dict(offers=len(raw), excluded_offers=len(raw)-len(sent), eligible_offers=len(sent),
                  outside_window=len(sent)-len(window), within_window=len(window), **counts,
                  source_pixels_checked=sum(r["source_pixels_checked"] for r in sent),
                  distinct_offered_roi=len({r["roi_sha256"] for r in sent}),
                  missing_dma=len(window)-counts["dma"], dma_without_raster=counts["dma"]-counts["raster"],
                  raster_without_texture=counts["raster"]-counts["texture"],
                  texture_without_wrapper=counts["texture"]-counts["wrapper"],
                  wrapper_without_full_sample=counts["wrapper"]-len(unique_full),
                  offers_without_observed_pixels=len(window)-len(ids),
                  publications=len(observed), distinct_markers=len(ids), repeated_marker_samples=len(observed)-len(ids),
                  distinct_a1_images=len({a["a1_sha256"] for a in observed}),
                  distinct_observed_roi=len({rows[i]["roi_sha256"] for i in ids}),
                  full=len(full), gnav_full=sum(a["gnav_full"] for a in observed),
                  full_markers=len(unique_full), full_latches=len(latches),
                  repeat_samples_of_latch=len(full)-len(latches), wire_pixels_only=len(observed)-len(full),
                  end_to_end=sum(a["end_to_end"] for a in full),
                  marker_changes=changes, span_us=span, change_hz=round(changes*1e6/span, 5) if span else None,
                  marker_regressions=sum(a["video_id"] > b["video_id"] for a, b in zip(observed, observed[1:])),
                  reasons=Counter(a["reason"] for a in samples if a.get("source") == kind and a["reason"]),
                  first_full_per_marker_us={k: distribution([a[k] for a in unique_full.values()])
                                            for k in ("source_to_latch_us", "source_to_sample_us", "offer_to_sample_us")})
    if full:
        a = full[0]
        report["first_full"] = {**rows[a["video_id"]], **{k: a[k] for k in
            ("frame", "latch", "latch_us", "sample_us", "published_us", "roi_exact", "a1_crc32")}}
    if kind == FILM:
        indices = [r["movie_ordinal"] for r in sent if r["movie_ordinal"] is not None]
        report.update(unique_file_indices=len({a["movie_index"] for a in observed}),
                      unique_against_fixture=sum(a.get("fixture_unique", False) for a in observed),
                      first_last_ordinal=[indices[0], indices[-1]] if indices else None,
                      unsampled_fixture_positions=indices[-1]-indices[0]+1-len(set(indices)) if indices else None,
                      repeated_fixture_positions=len(indices)-len(set(indices)) if indices else None)
    return report


def external_report(rows, samples, producer_info, origin, end, first_navi, diagnostic=False):
    external = [r for r in rows.values() if r["source"] == EXTERNAL]
    eligible = [r for r in external if "exclusion" not in r]
    eligible_ids = {r["frameId"] for r in eligible}
    _, headers, totals = producer_info
    ids = list(dict.fromkeys(r["frameId"] for r in external))
    missing = []
    previous = 0
    for i in ids:
        if i > previous+1:
            missing.append([previous+1, i-1])
        previous = i
    recorded = totals["published"] if totals else len(headers)
    if recorded > previous:
        missing.append([previous+1, recorded])
    windows: dict[str, dict[str, int]] | None = None
    if headers:
        windows = {}
        offered_ids = set(ids)
        for i, key in headers.items():
            us = key[1] // 1000 - origin
            phase = ("before_trace" if us < 0 else "after_end" if us > end else
                     "before_navi" if first_navi is None or us < first_navi else "navi_to_end")
            group = windows.setdefault(phase, dict(published=0, offered=0, unoffered=0))
            group["published"] += 1
            group["offered" if i in offered_ids else "unoffered"] += 1
    seen = [a for a in samples if a.get("source") == EXTERNAL and a["chain"] != "unclassified"]
    full = {a["frameId"] for a in seen if a["chain"] == "full"}
    verified = [a for a in seen if a["end_to_end"]]
    proved = {a["frameId"] for a in verified}
    first: dict[int, dict] = {}
    for a in verified:
        first.setdefault(a["frameId"], a)
    reasons = []
    if not ids:
        reasons.append("no_external_offer")
    if not totals:
        reasons.append("producer_total_unknown")
    if len(eligible) != len(external):
        reasons.append("sent_us_over_250ms")
    if any(not r["source_pixels_checked"] for r in eligible):
        reasons.append("original_frame_bytes_missing")
    if any(a.get("content_unique") is False for a in seen):
        reasons.append("indistinguishable_or_better_rival")
    if not proved:
        reasons.append("no_source_pixels_to_A1_proof")
    return dict(identity="C03 seq = C04 livi_seq = frameId", producer=totals, missing=reasons,
                producer_headers=len(headers), by_source_timestamp=windows,
                fallback=Counter(r["livi_status"] for r in rows.values() if r["source"] == MAP and "livi_status" in r),
                first=ids[0] if ids else None, last=ids[-1] if ids else None,
                distinct_offered=len(ids), repeats=len(external)-len(ids),
                distinct_eligible=len(eligible_ids), eligible_repeats=len(eligible)-len(eligible_ids),
                unoffered_ranges_inclusive=missing, unoffered_count=sum(b-a+1 for a, b in missing)
                if ids or totals or headers else None,
                skipped_between_first_last=ids[-1]-ids[0]+1-len(ids) if ids else None,
                unoffered_is_lower_bound=not bool(totals), distinct_with_pixels=len({a["frameId"] for a in seen}),
                distinct_full_from_CSI=len(full), distinct_end_to_end=len(proved),
                end_to_end_samples=len(verified), end_to_end_latches=len({a["latch"] for a in verified}),
                end_to_end_repeated_frameIds=len(verified)-len(proved),
                ambiguous_samples=sum(a.get("content_unique") is False for a in seen),
                first_verified_sample_per_frame_us=distribution([a["source_to_sample_us"] for a in first.values()]),
                first_verified_sample=next(iter(first.values()), None),
                distinct_offered_without_full=len(ids)-len(full), distinct_eligible_without_full=len(eligible_ids)-len(full),
                correspondence_verified=bool(proved) and not diagnostic,
                different_verified_payloads=len({r["roi_sha256"] for r in eligible if r["frameId"] in proved}))


def parked_offers(sources, trace, ticks):
    """Classify by independently verified times, never by the claimed vehicle sequence."""
    hold, release = trace["held"]["held_us"], trace["release"]["confirmed_us"]
    sent, pause = trace["request"], trace["pause_map"]
    sequences, covered = {}, False
    for row in sources:
        vid = row["video_id"]
        require("view-invalid" not in row.get("livi_status", ""), "VIEW interlock rejected this run")
        if row.get("video_source") != EXTERNAL:
            require("livi_view" not in row and "livi_vehicle_seq" not in row, "Unexpected VIEW metadata")
            if vid == pause["marker"]:
                covered = (row["video_source"] == MAP and row.get("livi_status") in ("view-hold", "commit-view-hold")
                           and hold <= row["sent_us"] < pause["monotonic_us"] < sent["host_us"])
            continue
        seq = int(row["sent_us"] >= hold)
        tag = row["livi_view"]
        require(vid and vid not in sequences and tag["binding"] == trace["binding"]
                and tag["instance"] == sent["instance"] and tag["confirmed_us"] == (release if seq else 0)
                and uint(row["livi_vehicle_seq"]) and row["livi_vehicle_seq"] == seq
                and tag["park_ns"] <= tag["commit_park_ns"], "Mixed VIEW identities or phases")
        if seq:
            require(row["livi_mono_ns"] // 1000 > release and tag["park_ns"] // 1000 > release
                    and row["livi_vehicle_us"] >= trace["ack_state"]["host_us"], "VIEW frame during command")
        for key, stamp in (("park_ns", "host_us"), ("commit_park_ns", "sent_us")):
            witness = ticks.get(tag[key])
            require(witness and (not seq or witness["start_ns"] // 1000 > release)
                    and witness["ns"] // 1000 <= row[stamp]
                    and row[stamp] * 1000 - witness["start_ns"] <= MAX_FEED_NS, "Missing or stale Park readback")
        sequences[vid] = seq
    require(covered and set(sequences.values()) == {0, 1}, "Missing GNAV barrier or pre/post VIEW source")
    return sequences


def verify_view(run, out, exp, sources, producer_path):
    """Only explicit, fully archived GNAV VIEW runs may use vehicle sequence one."""
    try:
        return _verify_view(run, out, exp, sources, producer_path)
    except (AttributeError, IndexError, KeyError, TypeError, RecursionError, OverflowError) as exc:
        raise ValueError("Incomplete parked VIEW evidence") from exc


def _verify_view(run, out, exp, sources, producer_path):
    from lab import wheel, wheel_geometry
    from .build import REV, RUNTIME
    from . import view_park, vss
    view_park.private(out, directory=True)
    for name in ("plan.json", "view.json", "source.json", "capture.log", "guest-exit.json"):
        view_park.private(out / name)
    plan, trace, source = (get(out / name) for name in ("plan.json", "view.json", "source.json"))
    spec, args = plan["view_once"], exp["args"]
    movie = "main_video" in plan
    compact = compact_profile(spec)
    require(not movie or (compact and plan.get("reproject") is True
                          and plan.get("source_age_limit_us") == AGE_US and plan.get("navi_ready") is True),
            "An unverified movie geometry cannot be used with VIEW")
    owner = view_park.binding(plan["cell"], run.name, source["run"], spec["nonce"])
    view_park.profile(args, get(run / "run.json")["options"], owner)
    data = out.parents[1] / "sessions" / owner["session"] / "data"
    view_park.private(data, directory=True)
    for path in (data.parent / "manifest.json", data / "exit.json", data / "capture.log", data / "feed.jsonl",
                 data / "events.jsonl", run / "vehicle.json", run / "run.json", run / "navigation.jsonl",
                 run / "mmi-peer.jsonl"):
        view_park.private(path)
    manifest = get(data.parent / "manifest.json")
    require(spec["contract"] == view_park.CONTRACT and spec["command"] == view_park.VIEW
            and spec["park"] == view_park.PARK and spec["roi_xywh"] == list(CLASSIC)
            and spec["count"] == 1 and spec["retries"] == 0 and trace["clock"] == CLOCK
            and plan["run"] == source["a1"] == trace["run"] == manifest["a1_run"] == run.name == out.name
            and plan["source"] == manifest["renderer"] == EXTERNAL and plan["input"] == manifest["source"] == "SIMULATED"
            and plan["instrument"] == "ORIGINAL AUDI" and plan["classification"] == "HYBRID"
            and trace["cell"] == manifest["a1_cell"] == owner["cell"] and source["data"] == str(data)
            and manifest["view"] == trace["binding"] == owner and manifest["run"] == owner["session"]
            and manifest["record"] is True and manifest["width"] == (1920 if movie else 1280)
            and manifest.get("wayland_video", False) is movie and manifest["external_network"] is False
            and manifest["revision"] == REV and manifest["image"] == RUNTIME
            and not manifest.keys() & {"road_run", "road_manual", "shared_media", "call_focus"}
            and exp["code"]["lab/wheel.py"] == sha(read(Path(wheel.__file__)))
            and exp["code"]["lab/wheel_geometry.py"] == sha(read(Path(wheel_geometry.__file__)))
            and not os.path.lexists(run / "scenario.json"), "Wrong parked VIEW contract")
    guest_exit = get(out / "guest-exit.json")
    require(type(guest_exit) is int and guest_exit in (0, 1), "Unexpected VIEW guest exit")
    require("error" not in trace, "VIEW capture failed. See view.json for the controller error")
    adapter = exp["code"]["lab/livi_frame.py"]
    require((adapter == sha(adapter_bytes(compact)) or (not compact and adapter == LEGACY_VIEW))
            and exp["code"]["lab/view_park.py"] == sha(read(Path(__file__).with_name("view_park.py"))),
            "Unknown VIEW adapter")
    # Keep closed runs reproducible. Authorize old engines only with the corresponding complete manifest.
    music_engine = "5317d7753d0e97477b64d812dfa7553e28f857ed136acc4f7add9d63f93e50a8"
    manifest_sha = sha(read(data.parent / "manifest.json"))
    archived = {
        "3dd12a8173e60857a20e98c5f4e80affb2d3663b90ebaab8f2c41f091e7c88b9":
            "b171171cff384c60385d460d9de82e05f28c8b991ad078bb1acd7fd45b368276",
        "30a50d1b2ef7852681e1089fff4576531188f2ebe14da14561bc80e5d1d3b9c4": music_engine,
        "2d0a36926816eef6ca7670a4d86e37c7ab39dbb8a2e9537ac2a79918c5ebe6cc": music_engine,
        "6181b30971dcbc0d4299276c63bc1c0867de3d689f63af01f099ccb6962f2d01": music_engine,
    }.get(manifest_sha)
    closed_movies = {
        "628f665cf10cd70e21e2aebb120b28dab6979c84575d0aee7b0995b5ca5bdad5",  # L9824
        "0508af9a56eda2af7202e1791f8288be97010e79b409cbd9d4c25265ead3e0f2",  # L9825
        "4bc94d1d35ad666e3aa95be52545c2ee2b309c753817b8f97e924f0e5b70c691",  # L9826
        "02d6d24aefcd24eab47b0fad8e6ba54973fc2649651c45ad69105e3b859f6834",  # L9827
        "9c5a757695610c2b7f16971ab4222622de79d364020890276abec9b0d058b241",  # L9828
    }
    original = {"engine.py": archived} if archived else {}
    if movie and manifest_sha in closed_movies:
        original.update({
            "engine.py": "d64b9384d055c2847df66ee515f84504a47d918d6409fa81ab6066369c337be7",
            "wayland.py": "c0a012ea7c10d4b05b3b43846a01ac74b01057da7c33b435f775e3a63c04f36f",
            "windows.py": "989f256edb4b467a2752cf576f73f900c1d07b63f8f951ab4a1a843a32784fd8",
        })
    modules: tuple[str, ...] = ("engine.py", "view_park.py", "cluster.py", "vss.py")
    if movie:
        modules += ("wayland.py", "windows.py", "video/movie.py", "video/observe.py", "video/session.py")
    for name in modules:
        staged = data.parent / "code/lab/livi" / name
        view_park.private(staged)
        expected = original.get(name) or sha(read(Path(__file__).parent / name))
        require(manifest["files"]["livi/" + name] == sha(read(staged)) == expected, "Wrong VIEW producer")
    ready, _, stopped = producer(producer_path)
    exits = get(data / "exit.json")
    require(producer_path == out / "capture.log" and sha(read(data / "capture.log")) == sha(read(producer_path))
            and (ready["width"], ready["height"]) == (1280, 720) and stopped and stopped["published"]
            and exits == {"weston" if movie else "bridge": 0, "audio": 0, "capture": 0, "core": 0, "xvfb": 0},
            "Unclosed VIEW producer")
    feed = lines(data / "feed.jsonl")
    for seq, row in enumerate(feed, 1):
        car = row["vehicle"]
        require(uint(row["seq"]) and row["seq"] == seq and row["scenario"] == "park" and row["scenario_id"] == 1
                and all(uint(row[k], True) for k in ("sample_ns", "start_ns", "ack_ns"))
                and (feed[seq-2]["ack_ns"] if seq > 1 else 0) <= row["sample_ns"] <= row["start_ns"] <= row["ack_ns"]
                and not row["controls"] and car["ignition"] is True and car["target_kmh"] is None
                and row["source"] == "SIMULATED" and car["selector"] == "P" and car["brake"] == .4
                and all(type(car[k]) in (int, float) and car[k] == 0
                        for k in ("speed_kmh", "tach_rpm", "throttle", "gear", "direction"))
                and vss.encode_viss({k: row["values"][k] for k in view_park.PARK}) == view_park.PARK,
                "Unparked LIVI input")
    events = lines(data / "events.jsonl")
    requests = [e for e in events if e["event"] == "request"]
    require([e["op"] for e in requests] == ["check", "media", "check"]
            and events[-1]["event"] == "shutdown" and events[-1]["exits"] == exits
            and all(a["ns"] <= b["ns"] for a, b in zip(events, events[1:]))
            and [e["name"] for e in events if e["event"] == "scenario"] == ["park"]
            and [e["different"] for e in events if e["event"] == "readback"] == [[], [], []]
            and [e["action"] for e in events if e["event"] == "media"] == ["play"]
            and {e["event"] for e in events} <= {"windows", "request", "media", "view_park", "readback", "scenario", "shutdown"},
            "Incomplete session or concurrent LIVI input")
    samples = [e for e in events if e["event"] == "view_park"]
    ticks = unique(samples, lambda e: view_park.park(e, owner, e["ns"]), "VIEW Park readback")
    for e in samples:
        require(e["seq"] <= len(feed) and feed[e["seq"]-1]["ack_ns"] <= e["start_ns"]
                and (e["seq"] == len(feed) or e["ns"] <= feed[e["seq"]]["sample_ns"]), "Unbound Park readback")
    log, req, ack = run / "qemu.log", trace["request"], trace["ack_state"]
    release = trace["release"]
    require(release == view_park.release(log, owner, trace["held"], req, ack, trace["ack_seen_us"],
                                        release["confirmed_us"])
            and trace["baseline"][-1]["monotonic_us"] <= trace["context"]["us"] <= trace["held"]["hold_us"]
            and trace["ack_seen_us"] < trace["first_after"]["monotonic_us"]
            <= trace["after_context"]["us"] <= release["confirmed_us"],
            "Unverified VIEW release")
    statuses = lines(run / "mmi-peer.jsonl")
    for phase, context in enumerate((trace["context"], trace["after_context"])):
        view_park.vehicle(context["vehicle"], req["instance"], context["us"])
        require(context["vehicle"]["seq"] == phase and context["id2"] in statuses
                and view_park.display(context, context["us"], compact=bool(phase))
                and (not phase or min(context["id2"]["host_us"], context["fpk"]["host_us"]) >
                     trace["ack_seen_us"]), "Missing parked NAVI context")
    transport = view_park.spi(log, req, ack, get(run / "vehicle.json"))
    route = lines(run / "navigation.jsonl")
    require(all(view_park.navigation(r) and uint(r["vehicle_seq"]) for r in route)
            and {r["vehicle_seq"] for r in route} == {0, 1}
            and all(a["vehicle_seq"] <= b["vehicle_seq"] and a["host_us"] < b["host_us"]
                    for a, b in zip(route, route[1:]))
            and next(r["host_us"] for r in route if r["vehicle_seq"]) >= transport["ack_us"],
            "Moving, mixed or incomplete GNAV sequence")
    seqs = parked_offers(sources, trace, ticks)
    compact_ms = plan.get("compact_csi_ms")
    if compact_ms is not None:
        require(movie and plan["csi_ms"] == 200 and type(compact_ms) is int
                and compact_ms in range(140, 191, 10), "Unknown Compact rate profile")
    for row in sources:
        if compact_ms and seqs.get(row["video_id"]) == 1:
            require(row.get("compact_interval_us") == compact_ms * 1000, "Missing Compact CSI period")
        else:
            require("compact_interval_us" not in row, "Unexpected Compact CSI period")
    if "source_age_limit_us" in plan:
        receipts = run / "view-csi.jsonl"
        view_park.private(receipts)
        expected = [[r["video_id"], r["livi_mono_ns"], r["sent_us"]] for r in sources if "livi_view" in r]
        require(plan["source_age_limit_us"] == AGE_US and lines(receipts) == expected,
                "Unverified VIEW source receipts")
        times = {marker: stamp // 1000 for marker, stamp, _ in expected}
        require(all(0 < shot["monotonic_us"] - times[shot["marker"]] <= AGE_US for shot in trace["baseline"]),
                "Expired VIEW baseline input")
    else:
        require(not os.path.lexists(run / "view-csi.jsonl"), "Missing VIEW age contract")
    lo = min(s["livi_mono_ns"] for s in sources if s.get("video_source") == EXTERNAL)
    hi = max(s["livi_view"]["commit_park_ns"] for s in sources if s.get("video_source") == EXTERNAL)
    # A Park receipt at CSI send alone does not cover the delayed A1 readback.
    final_publication = max(p["host_us"] for p in get(run / "published.json")) * 1000
    hi = max(hi, final_publication)
    require(any(ns <= hi <= row["start_ns"] + view_park.PARK_NS for ns, row in ticks.items()),
            "Missing Park coverage at final A1 publication")
    # Playback can be confirmed after the first decoded image. The parked controller
    # must wait for the positive native response before holding CSI for VIEW.
    response_ns = next(e["ns"] for e in events if e["event"] == "media")
    require(requests[1]["ns"] <= lo and requests[1]["ns"] <= response_ns
            and response_ns < (trace["held"]["hold_us"] * 1000 if movie else lo)
            and requests[-1]["ns"] // 1000 >= max(s["sent_us"] for s in sources),
            "Control command inside GNAV observation")
    require(min(ticks) <= lo and len({x["since_ns"] for x in samples if lo <= x["ns"] <= hi}) == 1
            and all(0 < b - a <= MAX_FEED_NS for a, b in zip(ticks, list(ticks)[1:]) if lo < b <= hi),
            "Gap in parked VIEW evidence")
    return seqs, dict(contract=view_park.CONTRACT, binding=owner, transport=transport, guest_exit=guest_exit,
                      compact_id2_us=trace["after_context"]["id2"]["host_us"],
                      compact_release_us=release["confirmed_us"], ack_seen_us=trace["ack_seen_us"],
                      park_readbacks=len(ticks), park_through_ns=hi, receipt_sha256=sha(read(out / "view.json")),
                      manifest_sha256=sha(read(data.parent / "manifest.json")), plan_sha256=sha(read(out / "plan.json")),
                      park_sha256=sha(read(data / "events.jsonl")), feed_sha256=sha(read(data / "feed.jsonl")))


def verify(run, fixture_path=None, archive=None, producer_path=None, roi="auto", *, diagnose_late_sent=False,
           view_out=None, reproject=False):
    before = snapshot(run)
    producer_before = sha(read(producer_path)) if producer_path else None
    exp, x86 = get(run / "experiment.json"), get(run / "x86.json")
    args = exp["args"]
    require(args["name"] == run.name and args["mmi_peer"] == "navigation" and args["csi"] == "video"
            and args["accel"] == x86["accel"] == "tcg" and all(args[k] == "True" for k in
            ("standalone", "confirm_plane", "input", "bap_nodes")), "Expected GNAV standalone TCG video")
    code = sha(json.dumps(exp["code"], sort_keys=True).encode())
    with (run / "lifecycle.trace").open("rb") as stream:
        header = stream.readline(128).split()
    require(header[0] == b"origin" and header[1].isdigit(), "Invalid trace origin")
    origin = int(header[1])
    with lzma.open(run / "timeline.json.xz") as stream:
        events = json.load(stream, object_pairs_hook=obj)
    ends = [e["us"] for e in events if e["name"] == "observation.end"]
    require(len(ends) == 1 and uint(ends[0], True)
            and all(type(e["us"]) is int for e in events)
            and all(a["us"] <= b["us"] for a, b in zip(events, events[1:])), "Unordered or open observation")
    end = ends[0]
    events = [e for e in events if e["us"] <= end]
    checks = {k: get(run / (k + ".json")) for k in ("capture", "rendering", "composite")}
    require(all(g["clock"] == CLOCK and g["category"] == "HYBRID" and type(g["passed"]) is bool
                for g in checks.values()), "Incorrect clock or bench profile")
    sources, pubs = get(run / "cluster-source.json"), get(run / "published.json")
    selected = profile(roi, exp["code"], sources)
    view = "lab/view_park.py" in exp["code"]
    require(view == (view_out is not None) and (view or not any("livi_view" in s for s in sources)),
            "A parked VIEW run requires its own evidence")
    view_summary = view_sequences = None
    if view:
        require(selected in ("classic", *COMPACT) and archive and producer_path and not fixture_path
                and not diagnose_late_sent, "VIEW requires the original frames and a verified layout")
        view_sequences, view_summary = verify_view(run, view_out, exp, sources, producer_path)
        # A failed guest remains a failed experiment even when the frame evidence is complete.
        guest_ok = view_summary["guest_exit"] == 0
        checks["guest"] = dict(passed=guest_ok, failures=[] if guest_ok else ["Guest exited with status 1"])
    require(view or selected not in COMPACT, "Compact coordinates require a confirmed VIEW session")
    archive_before = offered_snapshot(archive, sources)
    require(sources and len({s["instance"] for s in sources}) == 1, "Missing or mixed peer instances")
    previous, sent = 0, 0
    for i, s in enumerate(sources, 1):
        vid = s["video_id"]
        require(s["source"] == "LAB-PEER" and uint(s["frame"]) and s["frame"] == i and uint(vid)
                and uint(s["host_us"]) and uint(s["sent_us"]) and sent < s["host_us"] <= s["sent_us"]
                and (vid > previous if vid else s.get("video_source") is None),
                f"Invalid or duplicate offer: {i}")
        previous, sent = vid or previous, s["sent_us"]
    if any(s.get("video_source") == EXTERNAL for s in sources):
        require(args["nav_fsg"] == "0" and args["nav_drive"] == "False" and args["nav_tour"] == "0"
                and args.get("nav_bench_film", "None") == "None" and args.get("nav_strada", "False") == "False"
                and args.get("attach", "None") == args.get("lab_signal", "None") == "None",
                "External content outside the stationary profile")
    verify_bands(run, sources)
    rec = confirmations(run, pubs)
    transfers, rejected = replay(events, sources, checks["capture"]["records"], origin)
    producer_info = producer(producer_path)
    fixture = load_fixture(fixture_path, run) if fixture_path else None
    errors = late_offers(sources) if diagnose_late_sent else []
    bad_ids = {e["frameId"] for e in errors}
    bad_markers = {e["video_id"] for e in errors}
    exclusions = {s["video_id"]: ("sent_us_over_250ms" if s["video_id"] in bad_markers else "same_excluded_frameId")
                  for s in sources if s.get("video_source") == EXTERNAL and s["livi_seq"] in bad_ids}
    saved, samples, first, sync = planes(run, events, pubs, origin, end, fixture, exclusions,
                                        view=view_summary, phases=view_sequences)
    grid = None
    if reproject:
        require(archive and producer_path and selected in ("classic", *COMPACT)
                and not (diagnose_late_sent or fixture_path), "Reprojection requires recorded LIVI pixels")
        grid, projection = sampling_grid(run)
    rows = offers(run, sources, transfers, saved, origin, end, fixture, archive, producer_info, PROFILES.get(selected),
                  exclusions, view_sequences, grid)
    for a in samples:
        if a.get("marker") in rows:
            annotate(a, saved[a["a1_sha256"]], rows[a["marker"]], sync, end)
        elif a.get("marker"):
            a["reason"] = "unknown_marker"
    account(rows, samples)
    if diagnose_late_sent:
        for item in (*rows.values(), *samples):
            item["diagnostic_only"] = True
    metadata = ["experiment.json", "x86.json", "boot-files.json", "lifecycle.trace", "timeline.json.xz",
                "cluster-source.json", "cluster-bands.rgbx.gz", "mmi-peer.jsonl", "capture.json",
                "composite.json", "rendering.json", "published.json", "planes.json", "recording.json",
                "plane-confirmations.json"]
    proof = external_report(rows, samples, producer_info, origin, end, first, diagnose_late_sent)
    if view:
        metadata.extend(("run.json", "vehicle.json", "qemu.log", "navigation.jsonl"))
        if view_sequences is None:
            raise ValueError("Missing VIEW source sequence")
        require({view_sequences[a["video_id"]] for a in samples if a["end_to_end"] and a["source"] == EXTERNAL}
                == {0, 1}, "Missing verified LIVI pixels before or after VIEW")
    gates_ok = all(g["passed"] for g in checks.values())
    valid = proof["correspondence_verified"] and gates_ok
    status = ("diagnostic_invalid" if errors else "diagnostic_only") if diagnose_late_sent else (
        "verified" if valid else "not_verified")
    summary = dict(schema=1, run=run.name, revision=exp["revision"], code_sha256=code, category="HYBRID",
                   mode="diagnose_late_sent" if diagnose_late_sent else "strict", status=status, valid=valid,
                   errors=errors, excluded_frameIds=sorted(bad_ids), excluded_video_ids=sorted(exclusions),
                   excluded_A1_frames=[a["frame"] for a in samples if "exclusion" in a],
                   external_roi=selected, external_xywh=PROFILES.get(selected), gnav_xywh=C04,
                   livi_frame_sha256=exp["code"].get("lab/livi_frame.py"),
                   offered_originals_found=sum(info is not None for info in archive_before.values()),
                   stage_initrd_recorded=get(run / "boot-files.json")["stage.initrd"],
                   metadata_sha256={k: sha(read(run / k)) for k in metadata},
                   clock=CLOCK, origin_us=origin, end_us=end, first_navi_id2_us=first, sync_display_16_us=sync,
                   sample_interval_ms=rec["interval_ms"], source_rows=len(sources), video_offers=len(rows),
                   band_only=len(sources)-len(rows), dma_total=len(transfers), rejected_ipu_frames=rejected,
                   published=len(pubs), saved_A1_images=len(saved), unclassified=Counter(a["reason"] for a in samples
                       if a["chain"] == "unclassified"),
                   fixture_sha256=fixture["digest"] if fixture else None, producer_log_sha256=producer_before,
                   gates={k: dict(passed=g["passed"], failures=g["failures"]) for k, g in checks.items()},
                   all_gates_passed=gates_ok, external=proof,
                   sources={k: summarize(k, rows, samples) for k in (EXTERNAL, FILM, MAP)
                            if any(r["source"] == k for r in rows.values())})
    if view:
        summary["view"] = view_summary
    if reproject:
        counts: Counter[str] = Counter()
        distinct = set()
        for sample in samples:
            if "direct_roi_exact" not in sample:
                continue
            counts["published"] += 1
            counts["direct_below_80"] += int(5 * sample["direct_roi_exact"] < 4 * sample["roi_pixels"])
            key = sample["video_id"], sample["a1_sha256"]
            if key not in distinct:
                distinct.add(key)
                counts["distinct_pairs"] += 1
                counts["pixels"] += sample["roi_pixels"]
                counts["different"] += sample["roi_pixels"] - sample["roi_exact"]
        summary["reprojection"] = dict(**projection, comparisons=dict(counts), exact_required=True)
    require(snapshot(run) == before and archive_before == offered_snapshot(archive, sources)
            and (not producer_path or sha(read(producer_path)) == producer_before), "Inputs changed during verification")
    return summary, list(rows.values()), samples


def write_report(folder, summary, sent, samples):
    require(not os.path.lexists(folder), "Choose a new report directory")
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        target = Path(tmp) / "report"
        target.mkdir(mode=0o700)
        (target / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        for name, items in (("offers", sent), ("samples", samples)):
            with (target / (name + ".jsonl")).open("x") as stream:
                for item in items:
                    print(json.dumps(item, separators=(",", ":")), file=stream)
        files = sorted(target.iterdir())
        (target / "SHA256SUMS").write_text("".join(f"{sha(p.read_bytes())}  {p.name}\n" for p in files))
        target.rename(folder)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("run", type=Path, help="Closed GNAV run directory")
    parser.add_argument("--out", type=Path, help="New report directory outside the inputs")
    parser.add_argument("--fixture", type=Path, help="Pinned GNAV lab clip for historical controls only")
    parser.add_argument("--producer", type=Path, help="C03 stdout JSONL for one session")
    parser.add_argument("--frames", type=Path, help="Immutable C03 current.bin copies named <seq>.bin")
    parser.add_argument("--diagnose-late-sent", action="store_true",
                        help="Diagnostic report, exit 3 on completion. List sent_us ages over 250 ms and exclude every "
                             "offer and A1 sample of each affected frameId. All other checks remain strict.")
    parser.add_argument("--roi", choices=("auto", *PROFILES), default="auto",
                        help="External ROI: classic=712,291,496x279; c04=720,290,480x280. Default: detect")
    args = parser.parse_args()
    run = args.run.resolve(strict=True)
    if args.out:
        out = args.out.resolve()
        require(not out.is_relative_to(run) and not (args.frames and out.is_relative_to(args.frames.resolve()))
                and not os.path.lexists(args.out), "Choose a new location outside the evidence")
    result = verify(run, args.fixture, args.frames, args.producer, args.roi, diagnose_late_sent=args.diagnose_late_sent)
    summary = result[0]
    if args.out:
        write_report(out, *result)
    print(json.dumps(summary, indent=2))
    if args.diagnose_late_sent:
        return 3
    return 0 if summary["valid"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, EOFError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError,
            RecursionError, struct.error, lzma.LZMAError, zlib.error, subprocess.SubprocessError) as error:
        print(f"Cannot verify GNAV evidence: {error}", file=sys.stderr)
        sys.exit(2)
