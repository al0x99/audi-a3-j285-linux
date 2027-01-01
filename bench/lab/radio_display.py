"""Audit paired FM screenshots on a closed Linux bench. Read-only, JSON to stdout.

    python -B lab/radio_display.py L096 --require one1 two1 three1
    python -B lab/radio_display.py /path/to/L096 --reference /path/to/L095/radio

Calibration defaults to the adjacent L095/radio directory (D37). Exit 0 requires
a live, corroborated screenshot of each station and every requested shot.
Exit 1 means insufficient evidence, 2 invalid recording or calibration.
All times are absolute host CLOCK_MONOTONIC microseconds. Browser observations
bound the screenshot by collection order, not an independent central timestamp.
DMA corroboration and repeated observations are reported separately.
"""
import argparse
from collections import Counter
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import zlib

import numpy as np
from PIL import Image

if __package__:
    from . import capture, media_proof, proof, radio_proof, sync, transition, video_audit as va
    from .radio_proof import load
    from .retention import check_run, reader, timeline
    from .video_audit import check
else:
    import capture, media_proof, proof, radio_proof, sync, transition, video_audit as va
    from radio_proof import load
    from retention import check_run, reader, timeline
    from video_audit import check


CLOCK = "CLOCK_MONOTONIC"
VIEW = (2880, 1620)
SCREEN = (86, 150, 1546, 697)
PLAYER = (1630, 220, 2780, 670)  # Exclude the clock.
# Left, top, start of the final digit, right, bottom. Half-open pixel boxes.
TITLES = {"central": (1750, 340, 1900, 1930, 375),
          "cluster": (647, 328, 797, 827, 363),
          "native": (737, 234, 935, 975, 280)}
ERRORS = (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, AttributeError,
          RuntimeError, OverflowError, SyntaxError, zlib.error, Image.DecompressionBombError)


def png(path, size=VIEW):
    with reader(path) as stream:
        digest = sha256(stream.read()).hexdigest()
        stream.seek(0)
        with Image.open(stream, formats=["PNG"]) as image:
            check(image.size == size and image.mode == "RGB" and image.n_frames == 1,
                  f"Expected a single {size[0]}x{size[1]} RGB PNG: {path.name}")
            image.verify()
        stream.seek(0)
        with Image.open(stream, formats=["PNG"]) as image:
            return image.copy(), digest


def title(image, surface, references):
    """Match both 'Rai Radio' and its digit against the three independent list rows."""
    left, top, split, right, bottom = TITLES[surface]

    def scores(x, end, offset, width):
        patch = image.crop((x, top, end, bottom)).resize((width, 35), Image.Resampling.BILINEAR)
        white = np.asarray(patch).min(axis=2) > 128
        # The two-pixel border gives the 25 translations used in D37.
        crops = references[:, :, offset:offset + width + 4]
        windows = np.lib.stride_tricks.sliding_window_view(crops, white.shape, axis=(1, 2))
        union = (windows | white).sum(axis=(-2, -1))
        return ((windows & white).sum(axis=(-2, -1)) / union).max(axis=(1, 2))

    prefix = scores(left, split, 0, 150)
    digits = scores(split, right, 150, 30)
    second, best = np.argsort(digits)[-2:]
    match = min(prefix) >= .70 and digits[best] >= .65 and digits[best] - digits[second] >= .20
    return dict(station=int(best) + 1 if match else None, prefix_iou=round(float(min(prefix)), 4),
                digit_iou=digits.round(4).tolist())


def calibration(directory):
    if (directory / "radio").is_dir():
        directory /= "radio"
    listing, digest = png(directory / "one.png")
    rows = [listing.crop((1861, y - 2, 2045, y + 37)) for y in (314, 404, 496)]
    # Pin the order of the three manually read list rows, independent of PNG encoding.
    check(sha256(b"".join(row.tobytes() for row in rows)).hexdigest() ==
          "565a8814d11cf839dd1adef38d64af63292cfc1c8106dd81a39b218d4713c596", "Unexpected D37 list pixels")
    references = np.stack([np.asarray(row).min(axis=2) > 128 for row in rows])
    players = {}
    for path in sorted(directory.glob("*-player.png")):
        image, _ = png(path)
        station = title(image, "central", references)["station"]
        check(station and station not in players, f"Ambiguous D37 player: {path.name}")
        players[station] = image.crop(PLAYER).tobytes()
    check(players.keys() == {1, 2, 3}, "Missing D37 player reference")
    return references, players, digest


# Viewer font at 1440x810, DPR 2. Each 8x12 binary glyph encodes a decimal
# digit, in order. Segment the displayed scan independently of browser tokens.
DIGITS = (0x3c7ee3c3c3c3c3c3c3637e3c, 0xffff07070707070707070707, 0x7c7e070307060c083060c0ff,
          0x7c6e0707063e07030303effe, 0x0c0c1c1c3c6c6cccff0c0c0c, 0xffc0c0c0e0fe07030303effe,
          0x3e7ee0c0fcfec3c3c3c3673e, 0xff030706060c0c1818307060, 0x7ce6c3c3667ee7c3c3c3e77e,
          0x3c76c3c3c3677f3b03067e7c)


def glyph(mask, size=(8, 12)):
    small = Image.fromarray(mask.astype(np.uint8) * 255).resize(size, Image.Resampling.BOX)
    return int.from_bytes(np.packbits(np.asarray(small) >= 128).tobytes(), "big")


def number(mask):
    columns = np.flatnonzero(mask.any(axis=0))
    text = ""
    for part in np.split(columns, np.flatnonzero(np.diff(columns) > 1) + 1):
        block = mask[:, part]
        y = np.flatnonzero(block.any(axis=1))
        if not len(y):
            return None
        ink = block[y[0]:y[-1] + 1]
        if ink.shape == (3, 3):
            text += "."
            continue
        if ink.shape[0] != 21 or not 8 <= ink.shape[1] <= 17:
            return None
        bits = glyph(ink)
        first, second = sorted(((bits ^ ref).bit_count(), n) for n, ref in enumerate(DIGITS))[:2]
        if first[0] > 11 or second[0] - first[0] < 8:
            return None
        text += str(first[1])
    return text


def labels(image):
    """Read the run, live indicator and displayed frame, including first-frame labels."""
    def ink(box):
        return np.asarray(image.crop(box).getchannel("G")) > 95

    # Without a loaded raster the diagnostics row is two pixels higher (L095).
    top = next((y for y in (1224, 1222) if glyph(ink((86, y, 101, y + 30))) == 0x20606060606060607f0000), None)
    if top is None:
        return dict(state=None, run=None, frame=None)
    status = glyph(ink((476, top, 671, top + 30)), (40, 8))
    state = {0x48b022330c488020aa824ab039aa824b00212b024900212a82603000300c0000000000: "LIVE HYBRID",
             0x6e9180000004d000000044d100000004500000000530000000600d8000000000000000: "STALE"}.get(status)
    run = number(ink((101, 1220, 205, 1257)))
    scan = None
    for x, prefix in ((247, 0x8012102040802840218008406d8230200000000000000000),  # Scansione
                      (375, 0x2000000000000000000000008944040000000000000000)):  # Primo fotogramma
        if glyph(ink((86, 765, x, 800)), (32, 8)) == prefix:
            text = number(ink((x, 765, 550, 800)))
            # Italian grouping starts at five digits. Chromium also emits
            # ungrouped labels such as 7141 on a live scan.
            if text and re.fullmatch(r"[1-9](?:\d{3}|\d{0,2}(?:\.\d{3})*)", text):
                scan = int(text.replace(".", ""))
            break
    return dict(state=state, run="L" + run if run else None, frame=scan)


def different_pixels(image, native):
    """Reproduce the viewer's 4-bit bilinear sampling of the complete A1 image."""
    shown = np.asarray(image.crop(SCREEN))
    source = np.asarray(native, dtype=np.uint16)

    def coordinates(n, size):
        value, remainder = divmod((2 * np.arange(size) + 1) * n * 8, size)
        return value - 8, remainder == 0

    x, ties = coordinates(native.width, shown.shape[1])
    y, _ = coordinates(native.height, shown.shape[0])
    j, v = divmod(y, 16)
    v = v.astype(np.uint16)[:, None, None]

    def render(columns):
        i, u = divmod(columns, 16)
        u = u.astype(np.uint16)[None, :, None]
        rows = (16 - u) * source[:, i] + u * source[:, i + 1]
        return ((16 - v) * rows[j] + v * rows[j + 1]) // 256

    errors = (render(x) != shown).any(axis=2)
    # At exact horizontal boundaries Chromium can round down by one subpixel.
    # Accept that alternative only for a whole column, across all RGB channels.
    errors[:, ties] &= (render(x[ties] - 1) != shown[:, ties]).any(axis=(0, 2))
    return int(errors.sum())


def rasters(root, published, references):
    """The recorder saves the first occurrence of each BGRX raster, often on an earlier scan."""
    paths = {}
    for path in root.glob("live-*.bgrx*"):
        match = re.fullmatch(r"live-(\d+)\.bgrx(?:\.zlib)?", path.name)
        check(match and int(match[1]) in published, f"Unbound A1 file: {path.name}")
        digest = published[int(match[1])]["sha256"]
        check(digest not in paths, f"Duplicate A1 archive entry: {path.name}")
        paths[digest] = path

    @lru_cache(maxsize=6)
    def decode(digest):
        check(digest in paths, f"Missing A1 pixels for {digest}")
        path = paths[digest]
        data = capture.decode(path)
        check(sha256(data).hexdigest() == digest, f"A1 SHA-256 mismatch: {path.name}")
        image = Image.frombytes("RGB", proof.SIZE, data, "raw", "BGRX")
        different = np.count_nonzero(np.frombuffer(data, "<u4") & 0xffffff)
        return image, dict(file=path.name, sha256=digest, crc32=zlib.crc32(data),
                           different=int(different), title=title(image, "native", references))

    def get(frame):
        publication = published[frame]
        image, details = decode(publication["sha256"])
        check(details["different"] == publication["different"], f"Inconsistent A1 pixel count at scan {frame}")
        return image, details

    return get


def dma_audit(root, origin, stop, report):
    """Corroborate the saved timeline against device logs independently of the viewer."""
    try:
        history = timeline(root)
        end = stop - origin
        check([e["us"] for e in history if e["name"] == "observation.end"] == [end], "DMA clock mismatch")
        events = va.index_events(history, load(root / "totals.json"), end)
        va.corroborate(root, events, origin, end)
        excluded = Counter()
        verified = proof.publications(root, events, origin, end, excluded)
        report.update(status="checked", eligible_publications=len(verified), excluded=dict(excluded))
        return verified
    except ERRORS as exc:
        report.update(status="unverified", issue=f"{type(exc).__name__}: {exc}")
        return {}


class Recording:
    def __init__(self, root, references, report):
        self.root = root
        self.references = references
        browser = load(root / "browser.json")
        self.instance = browser["instance"]
        check(root.name == load(root / "experiment.json")["args"]["name"] == browser["run"]
              and browser["source"] == "P3853 BrowserFpk" and browser["running"] is False
              and isinstance(self.instance, str) and self.instance and not browser.get("error"),
              "Missing closed P3853 instance or inconsistent run")
        with reader(root / "lifecycle.trace") as stream:
            self.origin = int(stream.readline().split()[1])
            stream.seek(-128, 2)
            finish = int(stream.read().splitlines()[-1].split()[1])
        self.start = browser["started_us"]
        self.stop, = [t for t, name in load(root / "host.json") if name == "observation.end"]
        check(radio_proof.ordered(self.origin, self.start, self.stop, browser["stopped_us"])
              and self.stop <= finish, "Inconsistent browser and recording clocks")
        self.samples, status = sync.read_rows(root / "fpk-samples.jsonl", samples=True)
        check(status == "ok", f"Missing or invalid FPK history: {status}")
        self.times = [s["host_us"] for s in self.samples]
        rows = load(root / "published.json")
        check(load(root / "recording.json").get("confirm_plane") is True,
              "Per-publication A1 plane confirmation is required")
        capture.publication_planes(root, load(root / "planes.json"), rows)
        self.pubs = va.ordered(rows, "frame")
        self.raster = rasters(root, self.pubs, references)
        report.update(instance=self.instance, origin_us=self.origin, observation_end_us=self.stop,
                      plane_confirmed_publications=len(rows), dma={})
        self.verified = dma_audit(root, self.origin, self.stop, report["dma"])

    def dma(self, frame, raster, interval=None):
        row = self.verified.get(frame)
        out = dict(scan_verified=bool(row and row["sha256"] == raster["sha256"]
                                      and row["crc32"] == raster["crc32"]))
        if out["scan_verified"]:
            out.update(latch=row["latch"], latch_us=self.origin + row["us"], dma="1350/1350")
        if interval:
            # This pair need not include the displayed scan. A moving needle can
            # change the full raster even when the station title stays fixed.
            start, end = interval
            latches = {r["latch"] for r in self.verified.values()
                       if start < self.origin + r["us"] <= self.origin + r["published_us"] < end
                       and r["sha256"] == raster["sha256"] and r["crc32"] == raster["crc32"]}
            out["same_raster_pair_between_reads"] = next(
                ([n, n + 1] for n in sorted(latches) if n + 1 in latches), None)
        return out

    def reading(self, row):
        start, end, sample = row["start_us"], row["end_us"], row["reading"]
        check(row["run"] == self.root.name and row["clock"] == CLOCK and row["instance"] == self.instance,
              "Foreign RUDI run, clock or instance")
        check(radio_proof.ordered(self.start, start, sample["host_us"], end, self.stop)
              and 0 < end - start <= radio_proof.FRESH_US, "Invalid RUDI read interval")
        check(radio_proof.active(sample, "FM") and sample.get("isSelected") is True,
              "No active selected FM station")
        frequency = sample["frequencyKhz"]
        check(type(frequency) is int and frequency in (91000, 92000, 93000), "Unexpected FM frequency")
        station = frequency // 1000 - 90
        check(sample["name"] == f"Rai Radio {station}", "FM name and frequency disagree")
        return dict(start_us=start, host_us=sample["host_us"], end_us=end, station=station,
                    name=sample["name"], frequency_khz=frequency, route={k: sample[k] for k in radio_proof.ROUTE})

    def token(self, row):
        stamp = row["host_us"]
        urls = ("http://localhost:3857/display?display=10", "http://127.0.0.1:3857/display?display=10")
        check(row["session"] == self.instance and row.get("run", self.root.name) == self.root.name
              and row.get("clock", CLOCK) == CLOCK and row["mode"] == "live"
              and all(row[k] is True for k in ("connected", "visible", "showMMI", "image"))
              and row["url"] in urls and row["rect"] == [1440, 810],
              "Wrong viewer session, mode, visibility or geometry")
        item = row["previous"]
        frame, time = item["frame"], item["time"]
        check(type(frame) is int and frame in self.pubs and radio_proof.ordered(self.start, time, stamp, self.stop),
              "Invalid browser frame or timestamp")
        pub = self.pubs[frame]
        digest = pub["sha256"]
        check(item["token"] == f"HYBRID-A1-{frame}-{time}-{digest}" and time == pub["monotonic_us"]
              and pub["host_us"] <= stamp < time + va.AGE, "Stale or inconsistent HYBRID-A1 token")
        fpk = row["fpk"]
        check(media_proof.confirmed_audio(fpk, stamp, self.samples, self.times)
              and 0 <= stamp - fpk["host_us"] < va.AGE, "Unconfirmed or stale FPK Audio context")
        # Use the menus.advancing budgets on archived observations of both peers.
        recent = [r for r in self.samples if stamp - sync.BEAT_US < r["host_us"] <= fpk["host_us"]
                  and r["ready"] and sync.paired_context(r) == 32]
        check(all(fpk[side]["beats"] >= 3 and any(stamp - old["host_us"] < limit
                  and old[side][key] < fpk[side][key] for old in recent)
                  for side in sync.SIDES for key, limit in (("beats", sync.BEAT_US), ("displays", sync.STATUS_US))),
              "FPK peer counters did not advance")
        return dict(host_us=stamp, frame=frame, metadata_us=time, sha256=digest, fpk_us=fpk["host_us"])

    def controls(self):
        results = {}
        folder = self.root / "controls"
        for name in sorted({p.stem for p in folder.glob("*") if p.suffix in (".json", ".png")}):
            out = results[name] = dict(status="invalid")
            try:
                control = load(folder / (name + ".json"))
                meta = control["meta"]
                frame = meta["frame"]
                check(control.get("run", self.root.name) == self.root.name and control.get("clock", CLOCK) == CLOCK
                      and type(frame) is int and frame in self.pubs and type(meta["monotonic_us"]) is int
                      and {"category", "plane", "frame", "sha256", "monotonic_us"} <= meta.keys()
                      and meta.items() <= self.pubs[frame].items(), "Unbound control metadata")
                native, raster = self.raster(frame)
                image, digest = png(folder / (name + ".png"), proof.SIZE)
                check(image.tobytes() == native.tobytes(), "Control PNG differs from A1")
                audio = media_proof.confirmed_audio(control.get("fpk"), meta["monotonic_us"],
                                                    self.samples, self.times)
                out.update(status="matches_publication", frame=frame, png_sha256=digest, raster=raster,
                           fpk_audio_context=audio, dma=self.dma(frame, raster))
            except ERRORS as exc:
                out.update(issue=f"{type(exc).__name__}: {exc}")
        return results


def shot(run, name, players, controls):
    """Report each source separately, even when another source rejects the shot."""
    result = dict(status="rejected", issues=[], readings={}, tokens={})
    issues = result["issues"]
    folder = run.root / "radio"
    reads, tokens = result["readings"], result["tokens"]
    for field in ("a", "b", "pre", "post"):
        try:
            row = load(folder / f"{name}-{field}.json")
            if field in ("a", "b"):
                reads[field] = run.reading(row)
            else:
                tokens[field] = run.token(row)
        except ERRORS as exc:
            issues.append(f"{field}: {type(exc).__name__}: {exc}")
    interval = None
    if len(reads) == 2:
        a, b = reads["a"], reads["b"]
        if (a["route"] == b["route"] and a["station"] == b["station"]
                and 0 < b["start_us"] - a["end_us"] <= radio_proof.FRESH_US):
            interval = a["end_us"], b["start_us"]
        else:
            issues.append("RUDI route, station or timing changed between reads")

    try:
        image, digest = png(folder / (name + ".png"))
        view = labels(image)
        center = title(image, "central", run.references)
        cluster = title(image, "cluster", run.references)
        station = center["station"]
        player = image.crop(PLAYER).tobytes() == players.get(station)
        result["screenshot"] = dict(sha256=digest, **view, central=center, cluster=cluster, exact_player=player)
        if view["state"] != "LIVE HYBRID":
            issues.append(f"Viewer is {view['state'] or 'unreadable'}")
        if not player or cluster["station"] != station:
            issues.append("Missing or inconsistent FM player titles")
        if interval and station != reads["a"]["station"]:
            issues.append("Screenshot and RUDI station disagree")
        if len(tokens) != 2:
            return result
        pre, post = tokens["pre"], tokens["post"]
        frame = view["frame"]
        check(view["run"] == run.root.name and frame is not None, "Missing or foreign viewer run/scan label")
        check(0 < post["host_us"] - pre["host_us"] <= va.AGE and pre["fpk_us"] <= post["fpk_us"]
              and pre["frame"] < post["frame"] and pre["frame"] <= frame <= post["frame"]
              and frame in run.pubs, "Viewer scan outside an advancing browser interval")
        check(all(media_proof.confirmed_audio(s, s["host_us"], run.samples, run.times)
                  for s in run.samples if pre["fpk_us"] < s["host_us"] < post["fpk_us"]),
              "FPK left Audio during the browser observations")
        if interval:
            check(interval[0] < pre["host_us"] < post["host_us"] < interval[1],
                  "RUDI reads do not bracket the browser observations")
            result["bracket_us"] = [pre["host_us"], post["host_us"]]
        pub = run.pubs[frame]
        check(pub["host_us"] <= post["host_us"] < pub["monotonic_us"] + va.AGE,
              "Displayed scan is stale or later than the browser observation")
        native, raster = run.raster(frame)
        errors = different_pixels(image, native)
        result["publication"] = dict(frame=frame, plane_sample_us=pub["plane_sample_us"],
                                     published_us=pub["host_us"], raster=raster, different_pixels=errors,
                                     same_raster_controls=[k for k, c in controls.items()
                                                           if c.get("raster") == raster
                                                           and c["fpk_audio_context"]])
        result["dma"] = run.dma(frame, raster, interval)
        check(errors == 0, "Displayed A1 pixels differ from the labeled publication")
        check(raster["title"]["station"] == cluster["station"], "A1 title differs from screenshot")
        # A speed change can span the viewer observations. Require every
        # intervening published title to be identical, not every full raster.
        window = [p for n, p in run.pubs.items() if pre["frame"] <= n <= post["frame"]]
        result["window"] = dict(scans=len(window), distinct_rasters=len({p["sha256"] for p in window}))
        left, top, _, right, bottom = TITLES["native"]
        box = (left, top, right, bottom)
        pixels = native.crop(box).tobytes()
        check(all(run.raster(p["frame"])[0].crop(box).tobytes() == pixels for p in window),
              "A1 title changed within the browser interval")
        if not issues:
            result.update(status="observed", station=station)
    except ERRORS as exc:
        issues.append(f"{type(exc).__name__}: {exc}")
    return result


def summarize(shots, required):
    valid = [s for s in shots.values() if s["status"] == "observed"]
    routes = {tuple(s["readings"]["a"]["route"].values()) for s in valid}
    for s in valid:
        if len(routes) != 1 or any(other is not s and
                                  s["readings"]["a"]["start_us"] <= other["readings"]["b"]["end_us"] and
                                  other["readings"]["a"]["start_us"] <= s["readings"]["b"]["end_us"]
                                  for other in valid):
            s.update(status="rejected", station=None)
            s["issues"].append("Conflicting routes or overlapping capture windows")
    accepted = sorted((s["readings"]["a"]["start_us"], name, s["station"])
                      for name, s in shots.items() if s["status"] == "observed")
    observed = {n: [name for _, name, station in accepted if station == n] for n in (1, 2, 3)}
    missing = [name for name in required if shots.get(name, {}).get("status") != "observed"]
    passed = all(observed.values()) and not missing
    return dict(passed=passed, status="observed" if passed else "insufficient", observed=observed,
                required_not_observed=missing, two_per_station=all(len(names) >= 2 for names in observed.values()))


def analyze(root, reference=None, required=()):
    root = Path(root)
    if len(root.parts) == 1 and re.fullmatch(r"L\d{3,5}", root.name):
        root = radio_proof.RUNS / root
    reference = Path(reference) if reference else root.parent / "L095" / "radio"
    report = dict(run=root.name, status="invalid", passed=False, issues=[], clock=CLOCK, title_rois=TITLES,
                  roi_order="left, top, digit left, right, bottom (exclusive)", runner_exit_code=None,
                  reference=str(reference), central_frame_us=None, latency_us=None,
                  scope="One viewer PNG with bracketed reads and a confirmed A1 publication per station. "
                        "DMA and repeated shots are separate. No claim about audio, RF or CSI ownership.",
                  limits=["PNG files have no independent monotonic timestamp or capture-time digest. "
                          "The pre/post interval relies on acquisition order.",
                          "Equal reads do not rule out an intervening retune. Repeated pixels can be held."])
    try:
        check(len(set(required)) == len(required), "Repeated required shot")
        marker = root.parent.parent / (root.name + ".exit")
        if root.parent.parts[-3:] == (".local-mmi", "linux", "runs"):
            check(marker.is_file(), "Wait for the runner exit marker before reading a managed run")
        if root.parent.name == "runs" and marker.is_file():
            with reader(marker) as stream:
                report["runner_exit_code"] = int(stream.read(16))
            if report["runner_exit_code"]:
                report["limits"].append("The runner exited nonzero. This audit covers only the archived evidence.")
        check_run(root)
        before = transition.snapshot(root)
        references, players, report["reference_list_sha256"] = calibration(reference)
        run = Recording(root, references, report)
        controls = run.controls()
        folder = root / "radio"
        names = {path.stem for path in folder.glob("*.png")}
        names.update(path.stem[:-2] for path in folder.glob("*-[ab].json"))
        shots = {name: shot(run, name, players, controls) for name in sorted(names)}
        check(before == transition.snapshot(root), "Recording changed during analysis")
        report.update(shots=shots, controls=controls, **summarize(shots, required))
        observed = [name for names in report["observed"].values() for name in names]
        report["dma"]["unverified_scans"] = [n for n in observed if not shots[n]["dma"]["scan_verified"]]
        report["dma"]["without_pair_between_reads"] = [
            n for n in observed if not shots[n]["dma"]["same_raster_pair_between_reads"]]
        if not report["two_per_station"]:
            report["limits"].append("Fewer than two live, bracketed screenshots for at least one station.")
        if report["dma"]["without_pair_between_reads"]:
            report["limits"].append("Some screenshots lack two consecutive same-raster DMA latches between reads.")
    except ERRORS as exc:
        report["issues"].append(f"{type(exc).__name__}: {exc}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--reference", type=Path, help="D37 run or radio directory (default: adjacent L095/radio)")
    parser.add_argument("--require", nargs="+", default=[], metavar="SHOT",
                        help="Also require these screenshot stems")
    args = parser.parse_args()
    result = analyze(args.directory, args.reference, args.require)
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(2 if result["status"] == "invalid" else int(not result["passed"]))
