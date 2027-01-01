r"""Read the displayed civil clocks in saved dual-viewer PNGs, without DOM or host hints.

    python -B lab/central_clock.py .local-mmi/linux/runs/L096/radio --run L096
    python -B lab/central_clock.py example.png --reference central 5:18 reviewed.png
    D=.local-mmi/linux/runs/L107/radio
    python -B lab/central_clock.py "$D"/dual[123].png --audit-a1 .local-mmi/linux/runs/L107 \
        --reference central 5:45 "$D/dual1.png" --reference cluster 5:45 "$D/dual1.png"

Use 1440x810 CSS pixels at DPR 2, the Classic A1 layout and the central screen.
A reference is an independently read H:MM or HH:MM on the indicated display.
Only exact calibrated masks are decoded. No output image or persistent catalog.
Exit 0 requires a central reading for every input, 1 means incomplete readings,
2 invalid input. With --audit-a1, require both visible clocks to match the
bracketed host minute, verified A1 pixels and at least one held-out observation.
Include all reviewed minutes needed to calibrate the chosen PNGs.
"""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from zlib import crc32

import numpy as np
from PIL import Image

if __package__:
    from . import civil_time as civil, radio_display as viewer, radio_proof, replay, sync, video_audit as va
    from .video_audit import check
else:
    import civil_time as civil
    import radio_display as viewer
    import radio_proof
    import replay
    import sync
    import video_audit as va
    from video_audit import check


# Pixel coordinates in the complete 2880x1620 viewer. Keep vertical alignment
# and all antialiasing that survives the threshold. No rescaling or OCR guesses.
BOXES = {"central": (2670, 160, 2768, 192), "cluster": (632, 628, 764, 672)}
THRESHOLD = 140
TIME = re.compile(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]")
RUN = re.compile(r"L[0-9]{3,5}")
# D41: manually read L096/radio/{usb7a,one1,three118,return1,return2}.png.
# Identify those frames even if they are renamed or re-encoded as lossless PNG.
SOURCES = {
    "b32c9146f436f34707390887f5b9454b015f6e201a5ec0ef60de12e59780abf4": "usb7a",
    "4d1b4ed6e52a5b51107c374d6b2906d29509c5f24cb575f6b4c95935d5a66665": "one1",
    "a9dbba0e67108478f9bd3f1626739b2166b805252302156db4a5665af56a3665": "three118",
    "376745328b7ae19ef8816dd89d44676f1e2789795e6fbdafcf872a194b20a5df": "return1",
    "5eaca4871d1f579e9669534a901d7e443ff6c15c82e63edf7a7a0d2d71e643d3": "return2",
}
# Hash the full-height boolean mask for each connected run of ink columns.
# The same numeral can rasterize differently at a different subpixel phase.
GLYPHS = {
    "central": {
        "3f2e4f6dd13d2e3e0d8c9fe8ebb0f1fde5881e3d4b74e4bcaff65d8903636b28": ":",
        "b9713a189d1c1578cfc81af49529194e9599c1727a9d552a55fe6dc5643c422b": "1",
        "6ce5c5890d5af1491e6a9649b5919b32cab19f56d8192f4545c134fcfbaab3c1": "2",
        "ed8d71aa931f25a8f3b73b50497e8cf267e5170ca18da84a99c6b4ae2dd4c648": "3",
        "e10746755f811e9e88d9a6829906be661cabbdefb8e5c9498438b90d1512d6ac": "4",
        "81220584077ea81373ff3523a0ce9ce70ed53f0d0fcc5bd7de4549705ac48c93": "4",
        "8b0f4d3c0d6cac646d79c13a28201b990ec0919b4bf881f41437fe7865de3b77": "5",
    },
    "cluster": {
        "34354774eece9641179283de8e7cc4ba3bcefa280b51452a17c4afd35a3702b3": ":",
        "bab4c4f3e0c73d3fbeb7719c4cce14e24010d1b95e97466b9d82a38278e5b26e": "0",
        "bc83a620783fe6572a273d4ffe14bf2b540aac2b5c3725cb12f4493197209bcb": "0",
    },
}
# Twice the measured glyph centers, relative to each ROI. A new layout such
# as HH:MM must be observed in a reviewed reference before it is accepted.
LAYOUTS = {"central": {(81, 104, 125, end) for end in (153, 154, 155)},
           "cluster": {(82, 109, 138, 176)}}
# Fixed RGB anchors for the two display labels and the Angular readiness badge.
ANCHORS = {
    (476, 1224, 761, 1254): "b3dc6e7dbf3b91814742f78549627246ff17d6496a2b2dc3a57eb3c4abbdba33",
    (856, 1224, 1192, 1254): "6f7d74bfaf05a19a3b9dc3c4437873c7c6d7c989a737f7b4db6fe31fe312a45f",
    (1620, 731, 2084, 797): "e313fc5a022f741a40e02dfce5c94f62a8595cc6a20b111a14febd7680b2d78f",
}


def layout_issue(image, labels):
    if labels["state"] != "LIVE HYBRID":
        return labels["state"] or "unrecognized_viewer_state"
    if not RUN.fullmatch(labels["run"] or "") or not labels["frame"]:
        return "missing_run_or_frame"
    if any(sha256(image.crop(box).tobytes()).hexdigest() != digest for box, digest in ANCHORS.items()):
        return "unverified_dual_layout"
    return None


def segment(image, screen):
    ink = np.asarray(image.crop(BOXES[screen])).min(axis=2) > THRESHOLD
    edges = np.flatnonzero(np.diff(np.r_[False, ink.any(axis=0), False])).tolist()
    spans = list(zip(edges[::2], edges[1::2]))
    if len(spans) not in (4, 5) or spans[0][0] == 0 or spans[-1][1] == ink.shape[1]:
        raise ValueError("invalid_clock_geometry")
    keys = []
    for i, (left, right) in enumerate(spans):
        block = ink[:, left:right]
        rows = np.flatnonzero(block.any(axis=1))
        height = rows[-1] - rows[0] + 1
        if i == len(spans) - 3:
            if right - left not in (2, 3, 4) or np.count_nonzero(np.diff(rows) > 1) != 1:
                raise ValueError("invalid_separator")
        else:
            lo, hi = (15, 18) if screen == "central" else (20, 23)
            if not lo <= height <= hi or not 4 <= right - left <= hi or height != len(rows):
                raise ValueError("invalid_digit_geometry")
        keys.append(sha256(block.tobytes()).hexdigest())
    return tuple(left + right for left, right in spans), keys


def read_png(path):
    if path.suffix.lower() != ".png" or not 0 < path.lstat().st_size <= 32 * 1024 * 1024:
        raise ValueError(f"Expected a bounded viewer PNG: {path.name}")
    image, digest = viewer.png(path)
    if "transparency" in image.info:
        raise ValueError(f"Expected an opaque viewer PNG: {path.name}")
    return image, digest


class Catalog:
    def __init__(self):
        self.glyphs = {k: v.copy() for k, v in GLYPHS.items()}
        self.layouts = {k: v.copy() for k, v in LAYOUTS.items()}
        self.references = []

    def add(self, screen, value, path):
        if screen not in BOXES or not TIME.fullmatch(value):
            raise ValueError("Expected central or cluster and a valid H:MM or HH:MM")
        image, digest = read_png(path)
        issue = layout_issue(image, viewer.labels(image))
        if issue:
            raise ValueError(f"Rejected reference: {issue}")
        layout, keys = segment(image, screen)
        if len(keys) != len(value):
            raise ValueError("Reference text and clock layout differ")
        updated = self.glyphs[screen].copy()
        for key, character in zip(keys, value):
            if updated.setdefault(key, character) != character:
                raise ValueError("Reference contradicts a calibrated glyph")
        self.glyphs[screen] = updated
        self.layouts[screen].add(layout)
        self.references.append(dict(screen=screen, value=value, file=path.name, png_sha256=digest,
                                    rgb_sha256=sha256(image.tobytes()).hexdigest()))

    def read(self, image, screen):
        try:
            layout, keys = segment(image, screen)
        except ValueError as exc:
            return dict(time=None, reason=str(exc))
        if layout not in self.layouts[screen]:
            return dict(time=None, reason="uncalibrated_layout")
        missing = [i for i, key in enumerate(keys) if key not in self.glyphs[screen]]
        if missing:
            return dict(time=None, reason="uncalibrated_glyph", unknown_positions=missing)
        text = "".join(self.glyphs[screen][key] for key in keys)
        if not TIME.fullmatch(text):
            return dict(time=None, reason="invalid_civil_time")
        hour, minute = map(int, text.split(":"))
        return dict(time=text, hour=hour, minute=minute, minute_of_day=hour * 60 + minute)


def measure(image, catalog, expected_run=None):
    """Only raster evidence. The UI badge is a condition, not a time source."""
    labels = viewer.labels(image)
    issue = layout_issue(image, labels)
    if not issue and expected_run and labels["run"] != expected_run:
        issue = "unexpected_run"
    if issue:
        return dict(viewer=labels, status="rejected", reason=issue, central=None, cluster=None,
                    same_minute=None)
    central = catalog.read(image, "central")
    cluster = catalog.read(image, "cluster")
    both = central["time"] is not None and cluster["time"] is not None
    return dict(viewer=labels, status="observed" if central["time"] else "indeterminate",
                central=central, cluster=cluster,
                same_minute=(central["minute_of_day"] == cluster["minute_of_day"]) if both else None)


def inputs(paths):
    for path in paths:
        if path.is_symlink():
            raise ValueError(f"Refusing a symbolic link: {path.name}")
        if path.is_dir():
            files = sorted(p for p in path.iterdir() if p.suffix.lower() == ".png")
            if not files:
                raise ValueError(f"No PNGs in {path}")
            yield from files
        else:
            yield path


# Manually checked in L096/radio/return2.png. These fixed RGB crops test the
# visible title and elapsed/remaining pair independently of the USB filename.
PASSION = {
    "cluster_title": ((635, 330, 799, 379), "271c89260509387b6ed69be8a503882ea3baa7413300dee858fa3ab82857f20e"),
    "central_title": ((1742, 339, 1906, 388), "b3f6ee77c5f8d72d655e60f36bc5e8eca71ad9d8f1d003e6438b4706b53a4f74"),
    "cluster_times": ((823, 532, 986, 581), "ff948a9fb68d6c8dec65295607dc1c3fd05e3a08cff5f37a1ffea56cb1906f7a"),
    "central_times": ((2327, 475, 2490, 524), "8a6de2fa04f07e7fd95b88e39253114fcb864d4356eecd4ec86fa357fffd85a7"),
}


def token(run, row):
    """Use the FM auditor's Audio contract and admit the distinct paired home state."""
    fpk, stamp = row["fpk"], row["host_us"]
    context = sync.paired_context(fpk)
    if context == 32:
        return dict(context=context, **run.token(row))
    item = row["previous"]
    frame, time = item["frame"], item["time"]
    check(context == 176 and row["session"] == run.instance and row.get("run", run.root.name) == run.root.name
          and row.get("clock", viewer.CLOCK) == viewer.CLOCK and row["mode"] == "live"
          and all(row[k] is True for k in ("connected", "visible", "showMMI", "image"))
          and row["url"] in ("http://localhost:3857/display?display=10", "http://127.0.0.1:3857/display?display=10")
          and row["rect"] == [1440, 810] and type(frame) is int and frame in run.pubs
          and radio_proof.ordered(run.start, time, stamp, run.stop), "Invalid home viewer identity")
    pub = run.pubs[frame]
    digest = pub["sha256"]
    check(time == pub["monotonic_us"] and item["token"] == f"HYBRID-A1-{frame}-{time}-{digest}"
          and pub["host_us"] <= stamp < time + va.AGE, "Stale or inconsistent home scan")
    i = bisect_right(run.times, fpk["host_us"]) - 1
    check(sync.valid_sample(fpk) and fpk["ready"] and 0 <= stamp - fpk["host_us"] < va.AGE
          and i >= 0 and fpk["host_us"] - run.times[i] < sync.STATUS_US
          and all(fpk[k] == run.samples[i][k] for k in ("ready", *sync.SIDES))
          and all(fpk[k]["ack"] and fpk[k]["sync"] for k in sync.SIDES), "Unconfirmed home FPK sample")
    return dict(host_us=stamp, frame=frame, metadata_us=time, sha256=digest, fpk_us=fpk["host_us"], context=context)


def read_interval(run, a, b, pre, post):
    samples = []
    for row in (a, b):
        reading = row["reading"]
        check(row["run"] == run.root.name and row["instance"] == run.instance and row["clock"] == viewer.CLOCK
              and radio_proof.ordered(run.start, row["start_us"], reading["host_us"], row["end_us"], run.stop)
              and 0 < row["end_us"] - row["start_us"] <= radio_proof.FRESH_US, "Invalid RUDI observation")
        samples.append(reading)
    left, right = samples
    check(a["end_us"] < pre["host_us"] < post["host_us"] < b["start_us"]
          and b["start_us"] - a["end_us"] <= radio_proof.FRESH_US, "Unbounded screenshot interval")
    paused = all(radio_proof.active(s, "USB") and s.get("fileName") == "TRACK07.WAV"
                 and s.get("playbackState") == "PAUSED"
                 and type(s.get("currentPlaytime")) is int and s["currentPlaytime"] == 1
                 and s.get("totalPlayTime") == 15 for s in samples)
    return (a["end_us"], b["start_us"]), paused and all(left[k] == right[k] for k in radio_proof.ROUTE)


def host_window(pairs, start, stop):
    """Bracket the entire browser observation with real UTC samples. Never infer a digit."""
    left = bisect_right(pairs, start, key=lambda x: x[0]) - 1
    right = bisect_left(pairs, stop, key=lambda x: x[0])
    check(start < stop and 0 <= left < right < len(pairs), "Host samples do not enclose this screenshot")
    lo, hi = (pairs[i][1] for i in (left, right))
    minute = None
    if lo.replace(second=0, microsecond=0) == hi.replace(second=0, microsecond=0):
        local = lo.astimezone(civil.ROME)
        minute = local.hour * 60 + local.minute
    return dict(rome=[t.astimezone(civil.ROME).isoformat() for t in (lo, hi)], minute_of_day=minute)


def changes(rows, pairs, edges):
    """Two witnessed latches on each side. Shape changes are not optical time readings."""
    stages = []
    for row in rows:
        last = stages[-1][-1] if stages else None
        if not (last and civil.adjacent(last, row) and last["clocks"]["bottom"] and row["clocks"]["bottom"]
                and not civil.field_changes(stages[-1][0], row)["bottom"]):
            stages.append([])
        stages[-1].append(row)
    results = []
    for old, new in zip(stages, stages[1:]):
        if len(old) < 2 or len(new) < 2 or not civil.adjacent(old[-1], new[0]):
            continue
        b, c = old[-1], new[0]
        fields = civil.field_changes(b, c)["bottom"]
        if not fields:
            continue
        event = dict(latches=[s["latch"] for s in (*old[-2:], *new[:2])], fields=fields,
                     first_scan=c["publication_frame"], host_edge=None)
        # An observation gap or two crossed minutes cannot determine which tick changed the pixels.
        candidates = [e for e in edges if old[0]["us"] <= e["bracket_us"][0] < c["us"]]
        if len(candidates) == 1 and candidates[0]["bracket_us"][1] <= c["us"]:
            edge = candidates[0]
            lo, hi = edge["bracket_us"]
            # Use both observed UTC/monotonic pairs. The enclosing interval is authoritative.
            utc = datetime.fromisoformat(edge["utc"])
            estimates = [t + round((utc - wall).total_seconds() * 1e6)
                         for t, wall in pairs if t in (lo, hi)]
            event["host_edge"] = dict(rome=edge["to_rome"], fields_match=fields == edge["expected_fields"],
                                      first_latch_delay_us=[c["us"] - hi, c["us"] - lo],
                                      estimated_delay_us=sorted(c["us"] - t for t in estimates),
                                      previous_estimated_delay_us=sorted(b["us"] - t for t in estimates))
        results.append(event)
    return results


class A1Audit:
    def __init__(self, root, report):
        viewer.check_run(root)
        if root.parent.parts[-3:] == (".local-mmi", "linux", "runs"):
            with viewer.reader(root.parent.parent / (root.name + ".exit")) as status:
                report["runner_exit_code"] = int(status.read(16))
        self.snapshot = viewer.transition.snapshot(root)
        meta = viewer.load(root / "run.json")
        check(meta["options"]["name"] == root.name and meta["options"]["classic"] == "True"
              and meta["options"]["synthetic"] == "False" and meta["sha256"]["stage.initrd"] == civil.SW0088,
              "Expected an original SW0088 Classic recording")
        # No FM image calibration. Read the lossless BGRX archive directly.
        self.run = run = viewer.Recording(root, None, report)
        check(run.verified, "No corroborated DMA publications")
        sources = replay._sources(root, run.pubs, replay._manifest(root))
        self.files = {run.pubs[n]["sha256"]: source for n, source in sources.items()}
        check(len(self.files) == len(sources), "Duplicate A1 archive digest")
        issues = []
        self.pairs, edges = civil.host_minutes(root, run.origin, run.stop - run.origin, issues)
        check(not issues and self.pairs, ", ".join(issues) or "No paired UTC observations")
        report.update(host_samples=len(self.pairs), timezone="Europe/Rome", clock=viewer.CLOCK,
                      source="SW0088 HYBRID A1, verified latch and BGRX. Central pixels from the viewer PNG.",
                      passion_reference="L096/radio/return2.png, exact Passion and 0:01 | -0:14 RGB crops",
                      lower_clock=self.lower_clock(edges))

    def raw(self, pub):
        source = self.files[pub["sha256"]]
        data = source.read()
        check(sha256(data).hexdigest() == pub["sha256"] and crc32(data) == pub["crc32"],
              "Archive does not match the DMA scan")
        return source.path.name, data

    def lower_clock(self, edges):
        shapes, latches = {}, {}
        for pub in self.run.verified.values():
            key, n = pub["sha256"], pub["latch"]
            if key not in shapes:
                _, raw = self.raw(pub)
                bgr = np.frombuffer(raw, np.uint8).reshape(720, 1920, 4)[:, :, :3]
                shapes[key] = pub["crc32"], civil.inspect_pixels(bgr)[1]
            crc, clocks = shapes[key]
            check(crc == pub["crc32"], "The same A1 raster has conflicting scan CRCs")
            record = latches.setdefault(n, dict(pub, clocks=clocks))
            check(record["sha256"] == key and record["crc32"] == pub["crc32"], "Conflicting latch pixels")
        rows = list(latches.values())
        return dict(verified_latches=len(rows), visible=sum(bool(r["clocks"]["bottom"]) for r in rows),
                    changes=changes(rows, self.pairs, edges))

    def shot(self, path, image, row):
        run = self.run
        check(row["viewer"]["run"] == run.root.name and row["viewer"]["state"] == "LIVE HYBRID"
              and path.parent.resolve() == (run.root / "radio").resolve()
              and re.fullmatch(r"[A-Za-z0-9_-]+", path.stem), "Foreign screenshot location")
        a, before, after, b = [viewer.load(path.with_name(f"{path.stem}-{s}.json"))
                               for s in ("a", "pre", "post", "b")]
        pre, post = token(run, before), token(run, after)
        frame = row["viewer"]["frame"]
        check(pre["frame"] <= frame <= post["frame"] and pre["frame"] < post["frame"]
              and 0 < post["host_us"] - pre["host_us"] <= va.AGE
              and pre["fpk_us"] <= post["fpk_us"] and pre["context"] == post["context"],
              "Displayed scan outside one advancing browser interval")
        check(all(s["ready"] and sync.paired_context(s) == pre["context"] for s in run.samples
                  if pre["fpk_us"] < s["host_us"] < post["fpk_us"]), "FPK context changed during capture")
        bounds, paused = read_interval(run, a, b, pre, post)
        check(frame in run.verified, "Displayed scan lacks a verified latch")
        pub = run.verified[frame]
        check(run.origin + pub["published_us"] <= post["host_us"] < run.origin + pub["metadata_us"] + va.AGE,
              "Displayed scan is stale or later than the observation")
        file, raw = self.raw(pub)
        source = Image.frombytes("RGB", (1920, 720), raw, "raw", "BGRX")
        errors = viewer.different_pixels(image, source)
        check(errors == 0, f"Displayed A1 differs from the verified scan at {errors} pixels")
        dma = run.dma(frame, dict(sha256=sha256(raw).hexdigest(), crc32=crc32(raw)), bounds)
        check(dma["scan_verified"], "Unconfirmed A1 DMA")
        window = [p for n, p in run.pubs.items() if pre["frame"] <= n <= post["frame"]]
        check(all(p["sha256"] == pub["sha256"] and p["frame"] in run.verified for p in window),
              "Unverified or changing A1 in the browser interval")
        host = host_window(self.pairs, pre["host_us"] - run.origin, post["host_us"] - run.origin)
        matches = {k: (None if host["minute_of_day"] is None or row[k]["time"] is None
                       else row[k]["minute_of_day"] == host["minute_of_day"]) for k in BOXES}
        return dict(pre=pre, post=post, reads_us=bounds, scans=len(window), file=file, dma=dma,
                    sha256=pub["sha256"], crc32=pub["crc32"], published_us=run.origin + pub["published_us"],
                    different_pixels=errors, host=host, host_matches=matches, track07_paused=paused,
                    passion={k: sha256(image.crop(box).tobytes()).hexdigest() == digest
                             for k, (box, digest) in PASSION.items()})


def analyze(paths, references=(), expected_run=None, audit_a1=None):
    report = dict(status="invalid", passed=False, issues=[], samples=[],
                  source="viewer_png", expected_run=expected_run, dom_time=None, host_time=None, central_frame_us=None,
                  scope="passed requires central optical readings only. Clock agreement is separate.",
                  geometry=dict(view=viewer.VIEW, xyxy_exclusive=BOXES, min_rgb_above=THRESHOLD),
                  limits=[
                      "Optical readings only. No DOM, RUDI, wall time or guest time is used.",
                      "LIVE HYBRID is the visible badge, not independent freshness or DMA evidence.",
                      "A still PNG cannot prove progression, latency or synchronization.",
                      "Only calibrated masks on this viewer layout are accepted. Unexpected digits stay unknown.",
                      "L096 glyph sources are calibration examples, not independent validation."
                  ])
    try:
        if expected_run is not None and not RUN.fullmatch(expected_run):
            raise ValueError("Expected a run identifier such as L096")
        audit = None
        if audit_a1 is not None:
            root = Path(audit_a1)
            check(RUN.fullmatch(root.name) and expected_run in (None, root.name), "Unexpected audit run")
            expected_run = root.name
            report.update(expected_run=expected_run, a1_audit={}, host_time="Paired UTC and host monotonic samples",
                          scope="Require a verified scan and both clocks matching Rome on every input, "
                                "including at least one non-calibration observation.",
                          limits=[
                              "Only PNG pixels supply time readings. Never infer a digit from host or RUDI.",
                              "The central surface has no frame timestamp. The bracket relies on collection order.",
                              "A1 changes are shape comparisons, not decoded minutes. Delay estimates interpolate "
                              "between host samples. They do not measure the central display.",
                              "Held-out refers to PNGs. New minute combinations still use calibrated glyphs. "
                              "Times outside each screen’s references use minutes since midnight.",
                              "No claim about audio, continuous playback, the date or CSI ownership."
                          ])
            audit = A1Audit(root, report["a1_audit"])
            if report["a1_audit"].get("runner_exit_code"):
                report["limits"].append("The runner exited nonzero. This verdict covers only archived clock evidence.")
        catalog = Catalog()
        for screen, value, path in references:
            catalog.add(screen, value, Path(path))
        report["calibration"] = dict(
            built_in="L096/radio: " + ", ".join(SOURCES.values()),
            extra=catalog.references,
            digits={k: sorted(set(v.values()) - {":"}) for k, v in catalog.glyphs.items()})
        explicit = {ref["rgb_sha256"] for ref in catalog.references}
        seen = set() if audit else explicit.copy()
        for path in inputs(paths):
            row = dict(file=str(path))
            report["samples"].append(row)
            try:
                image, digest = read_png(path)
                row["png_sha256"] = digest
                pixels = sha256(image.tobytes()).hexdigest()
                row["rgb_sha256"] = pixels
                row["calibration_source"] = SOURCES.get(pixels)
                if pixels in seen:
                    row.update(status="rejected", reason="duplicate_or_explicit_reference")
                    continue
                seen.add(pixels)
                row.update(measure(image, catalog, expected_run))
                if audit and row["status"] != "rejected":
                    row["calibration_screens"] = sorted(BOXES if row["calibration_source"] else {
                        r["screen"] for r in catalog.references if r["rgb_sha256"] == pixels})
                    row["role"] = "calibration" if row["calibration_screens"] else "observation"
                    row["a1"] = audit.shot(path, image, row)
                    row["clocks_verified"] = all(v is True for v in row["a1"]["host_matches"].values())
            except viewer.ERRORS as exc:
                row.update(status="invalid", reason=f"{type(exc).__name__}: {exc}")
        counts = Counter(row["status"] for row in report["samples"])
        report["counts"] = dict(counts)
        report["agreement"] = dict(same=sum(s.get("same_minute") is True for s in report["samples"]),
                                   different=sum(s.get("same_minute") is False for s in report["samples"]),
                                   unknown=sum(s.get("same_minute") is None for s in report["samples"]))
        if audit and counts:
            check(viewer.transition.snapshot(audit.run.root) == audit.snapshot, "Recording changed during audit")
            rows = report["samples"]
            scans = [s for s in rows if "a1" in s]
            spans = sorted(s["a1"]["reads_us"] for s in scans)
            check(all(a[1] < b[0] for a, b in zip(spans, spans[1:])), "Overlapping capture windows")
            accepted = [s for s in scans if s["clocks_verified"]]
            held_out = [s for s in accepted if s["role"] == "observation"]
            trained = {s["a1"]["sha256"] for s in scans if "cluster" in s["calibration_screens"]}
            outside = {}
            for screen in BOXES:
                # A different PNG can show exactly the same minute as the calibration image.
                # Count a new H:MM combination only when that screen has no reference for it.
                annotated = set(range(281, 286)) if screen == "central" else {0}  # L096, 4:41–4:45 versus 0:00
                for ref in catalog.references:
                    if ref["screen"] == screen:
                        hour, minute = map(int, ref["value"].split(":"))
                        annotated.add(hour * 60 + minute)
                outside[screen] = sorted({s[screen]["minute_of_day"] for s in accepted} - annotated)
            report["a1_audit"].update(
                minutes_outside_references=outside,
                scans_verified=len(scans), clocks_verified=len(accepted), held_out_verified=len(held_out),
                distinct_rasters=len({s["a1"]["sha256"] for s in scans}),
                held_out_reusing_calibration_raster=sum(s["a1"]["sha256"] in trained for s in held_out),
                track07_paused=sum(s["a1"]["track07_paused"] for s in scans),
                passion_both=sum(all(s["a1"]["passion"].values()) for s in scans))
            passed = bool(held_out) and len(accepted) == len(rows)
            report.update(passed=passed, status="observed" if passed else "partial" if accepted else "indeterminate")
        elif counts["invalid"] or not counts:
            report["issues"].append("Invalid or missing viewer PNGs")
        elif len(report["samples"]) == counts["observed"]:
            report.update(status="observed", passed=True)
        else:
            report["status"] = "partial" if counts["observed"] else "indeterminate"
    except viewer.ERRORS as exc:
        report["issues"].append(f"{type(exc).__name__}: {exc}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", type=Path, nargs="+", help="Viewer PNGs or directories of PNGs (non-recursive)")
    parser.add_argument("--run", help="Require this visible run identifier on observations")
    parser.add_argument("--reference", nargs=3, action="append", default=[], metavar=("SCREEN", "H:MM", "PNG"),
                        help="Add an independently reviewed central or cluster reference for this invocation")
    parser.add_argument("--audit-a1", type=Path, metavar="RUN_DIR",
                        help="Check paired PNGs against DMA, A1 publications and UTC samples from a closed run")
    args = parser.parse_args()
    result = analyze(args.paths, args.reference, args.run, args.audit_a1)
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(2 if result["status"] == "invalid" else int(not result["passed"]))
