"""Measure the two outer J285 rims in a closed A1 archive (H19, step 4).

Use RUN --edges-us PRESS RELEASE with independently established VIEW handler
times. All timestamps except origin_us are host CLOCK_MONOTONIC microseconds
from lifecycle.trace's origin. Three 25 s windows start at vehicle issue.
Without edges, inspect requests or use --idle-us START [START ...] for
command-free controls. No SPI, handler, focus, causality or M15 verdict.

The detector expects one bright, thin arc per half of the 1920x720 raster,
at least 140 px wide and spanning the Classic 145..395 degree sector.
Diameters are horizontal outer widths, in left/right order. A change must
clear 10 px on both sides on two consecutive latches and persist, allowing
2 px of jitter. Partial or ambiguous coverage cannot establish a negative.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import pairwise
import json
from pathlib import Path
from zlib import crc32

import numpy as np
from scipy import ndimage

if __package__:
    from . import civil_time, dials, proof, replay, retention, wheel
else:
    import civil_time, dials, proof, replay, retention, wheel


MIN_CHANGE = 10
JITTER = 2
ANGLES = np.deg2rad(np.arange(145, 396))[:, None]
CLASSIC = [(608, 375, 371), (608, 1545, 371)]  # Only the needle reader needs this calibration.


def brightness(data):
    pixels = np.frombuffer(data, np.uint8).reshape(720, 1920, 4)
    # A saturated rim can change hue. Do not select by green alone, or count X.
    return np.maximum(np.maximum(pixels[:, :, 0], pixels[:, :, 1]), pixels[:, :, 2])


def radial(image, rim, offsets):
    diameter, cx, cy = rim
    radii = diameter / 2 + np.asarray(offsets)
    x = np.floor(cx + np.cos(ANGLES) * radii).astype(int)
    y = np.floor(cy + np.sin(ANGLES) * radii).astype(int)
    inside = (x >= 0) & (x < 1920) & (y >= 0) & (y < 720)
    return image[y.clip(0, 719), x.clip(0, 1919)] * inside


def rims(data):
    """Measure horizontal outer edges. Validate the open arc on both sides of 270°."""
    light = brightness(data)
    labels, _ = ndimage.label(light > 115, np.ones((3, 3)))
    candidates = [[], []]
    for label, (y, x) in enumerate(ndimage.find_objects(labels), 1):
        diameter = x.stop - x.start
        if diameter < 140 or not .8 * diameter <= y.stop - y.start <= 1.02 * diameter:
            continue
        radius = diameter / 2
        cx, cy = x.start + radius, y.start + radius
        if not (0 < x.start < x.stop < 960 or 960 < x.start < x.stop < 1920):
            continue
        # A needle may touch the rim. Check the circumference, not all connected
        # ink. A wider concentric arc (including a partial startup dial) rules
        # out the inner ring even if the outer one is dim or interrupted.
        rim = (diameter, cx, cy)
        arc = (radial(labels, rim, [-3, -2, -1, 0]) == label).any(axis=1)
        if arc.mean() < .98 or (radial(light, rim, [-10]) > 80).mean() >= .1:
            continue
        outside = radial(light, rim, np.arange(3, radius))
        if (outside > 55).mean(axis=0).max() < .3:
            candidates[int(cx > 960)].append(rim)
    if all(len(side) == 1 for side in candidates):
        return [side[0] for side in candidates]


def nested(large, small):
    """A smaller edge already visible inside the large dial may just be its inner ring."""
    light = brightness(large["source"].read())
    for rim in small["rims"]:
        profile = radial(light, rim, [-3, -2, -1, 0, 3])
        outline = (profile[:, :4].max(axis=1) > 115) & (profile[:, 4] < 80)
        if outline.mean() >= .9:
            return True
    return False


def rgb_change(before, after):
    """Locate a clock-only change without interpreting the digits."""
    mask = ((np.frombuffer(before, "<u4") ^ np.frombuffer(after, "<u4")) & 0xffffff) != 0
    mask = mask.reshape(720, 1920)
    counts = {}
    for name in civil_time.CLOCKS:
        x, y, right, bottom = civil_time.AREAS[name][0]
        counts[name] = int(mask[y:bottom, x:right].sum())
    return dict(pixels=int(mask.sum()), clock_regions=counts)


def recording(directory):
    retention.check_run(directory)
    if proof.load(directory / "run.json")["options"]["name"] != directory.name:
        raise ValueError("Wrong run identity")
    with retention.reader(directory / "lifecycle.trace") as stream:
        origin = int(stream.readline().split()[1])
        stream.seek(max(0, stream.seek(0, 2) - 128))
        finish = int(stream.read().splitlines()[-1].split()[1])
    events = defaultdict(list)
    vehicle = []
    rows = retention.timeline(directory)
    if any(a["us"] > b["us"] for a, b in pairwise(rows)):
        raise ValueError("Unordered timeline")
    for row in rows:
        if row["name"] in ("gpu.proof", "gpu.present", "observation.end"):
            events[row["name"]].append(row)
        elif row["name"].startswith("vehicle."):
            vehicle.append(row)
    end, = (r["us"] for r in events["observation.end"])
    if not 0 < end <= finish - origin:
        raise ValueError("Observation outside closed lifecycle")
    saved = proof.load(directory / "vehicle.json")
    for row in saved:
        row["us"] = row.pop("host_us") - origin
    if vehicle != saved:
        raise ValueError("Vehicle log disagrees with timeline")
    if any(r["name"] not in ("vehicle.request", "vehicle.spi_ack") for r in vehicle):
        raise ValueError("Unexpected vehicle event")
    requests = [r for r in vehicle if r["name"] == "vehicle.request"]
    for r in requests:
        if (not isinstance(r["instance"], str) or not r["instance"]
                or any(type(r[k]) is not int for k in ("seq", "speed_kmh", "tach_rpm", "issued_us", "us"))
                or r["seq"] <= 0):
            raise ValueError("Invalid vehicle request")
        r["issued_us"] -= origin
        if not 0 <= r["issued_us"] <= r["us"] < end:
            raise ValueError("Inconsistent request times")
    if any(a["us"] >= b["issued_us"] for a, b in pairwise(requests)):
        raise ValueError("Overlapping requests")
    return origin, end, requests, events


def latches(directory, events, origin, end):
    """Use replay's original rasters, never its sampled viewer timeline."""
    rejected = Counter()
    pubs = proof.publications(directory, events, origin, end, rejected)
    published = {p["frame"]: p for p in proof.load(directory / "published.json")
                 if p["plane"] == "A1" and p["category"] == "HYBRID"}
    sources = replay._sources(directory, published, replay._manifest(directory))
    by_sha = {}
    for frame, source in sorted(sources.items()):
        by_sha.setdefault(published[frame]["sha256"], source)
    samples = {}
    last_raw = None
    previous = {}
    for pub in pubs.values():
        number, digest = pub["latch"], pub["sha256"]
        if number in samples:
            if samples[number]["sha256"] != digest:
                raise ValueError(f"Conflicting publications for latch {number}")
            continue
        source = by_sha.get(digest)
        if source is None:
            rejected["missing_raster"] += 1
            continue
        change = None
        if digest != previous.get("sha256"):
            raw = source.read()
            if sha256(raw).hexdigest() != digest:
                raise ValueError(f"Unverified A1 pixels: {source.path.name}")
            geometry = rims(raw)
            previous = dict(sha256=digest, crc32=crc32(raw), rims=geometry,
                            needles=dials.read(raw) if geometry == CLASSIC else {})
            if last_raw is not None:
                change = rgb_change(last_raw, raw)
            last_raw = raw
        if previous["crc32"] != pub["crc32"]:
            raise ValueError(f"A1 scan CRC mismatch at latch {number}")
        samples[number] = dict(pub, source=source, file=source.path.name, change=change,
                               rims=previous["rims"], needles=previous["needles"])
    missing = {p["latch"]: p["us"] for p in events["gpu.present"]
               if 0 <= p["us"] < end and p["latch"] not in samples}
    coverage = dict(verified_latches=len(samples), measured_pairs=sum(bool(p["rims"]) for p in samples.values()),
                    rejected_publications=dict(rejected))
    return list(samples.values()), missing, coverage


def witness(row):
    out = {k: row[k] for k in ("latch", "us", "published_us", "latch_frame", "publication_frame",
                               "file", "sha256", "crc32")}
    if row["rims"]:
        out.update(diameter_px=[r[0] for r in row["rims"]], center_px=[r[1:] for r in row["rims"]])
    return out


def stable(rows):
    return (len(rows) >= 2 and all(r["rims"] for r in rows)
            and bool(np.ptp([r["rims"] for r in rows], axis=0).max() <= JITTER))


def diameters(rows):
    return np.array([[rim[0] for rim in r["rims"]] for r in rows], dtype=int).reshape(-1, 2)


def gaps(rows, missing, start, stop):
    """Include the two ends of the interval. Never bridge a missing latch."""
    times = [start, *(r["us"] for r in rows), stop]
    delay = max(b - a for a, b in pairwise(times))
    absent = [n for n, t in missing.items() if start <= t < stop]
    unreadable = [r["latch"] for r in rows if not r["rims"]]
    consecutive = all(a["latch"] + 1 == b["latch"] for a, b in pairwise(rows))
    continuous = (len(rows) >= 2 and not absent and not unreadable
                  and consecutive and delay <= proof.MAX_AGE_US)
    return dict(continuous=continuous, max_gap_us=delay, consecutive=consecutive,
                missing_latches=absent, unreadable_latches=unreadable)


def window(samples, missing, start, limit):
    stop = min(start + wheel.WINDOW_US, limit)
    # A latch published across the deadline cannot confirm a response.
    rows = [r for r in samples if start <= r["us"] and r["published_us"] < stop]
    prior = [r for r in samples if r["published_us"] < start and start - r["us"] <= proof.MAX_AGE_US][-2:]
    anchor = prior[0]["us"] if prior else start
    span = [r for r in samples if anchor <= r["us"] < stop]
    check = gaps(span, missing, anchor, stop)
    full = stop - start == wheel.WINDOW_US
    baseline = stable(prior)
    valid = (full and check["continuous"] and len(rows) >= 2 and baseline
             and stop - rows[-1]["us"] <= proof.MAX_AGE_US)
    measured = diameters(r for r in rows if r["rims"])
    ranges = [[int(d.min()), int(d.max())] for d in measured.T] if len(measured) else []
    angles = {}
    for instrument in ("rpm", "kmh"):
        values = [r["needles"][instrument]["angle"] for r in rows if r["needles"].get(instrument)]
        if values:
            angles[instrument] = [min(values), max(values)]
    changes = [r for r in rows if r["change"] and r["change"]["pixels"]]
    clocks = [dict(latch=r["latch"], us=r["us"], **r["change"]) for r in changes
              if r["change"]["pixels"] == sum(r["change"]["clock_regions"].values())]
    return dict(start_us=start, stop_us=stop, full_window=full, valid=valid, **check,
                baseline=[r["latch"] for r in prior], stable_baseline=baseline,
                latches=len(rows), first=rows[0]["latch"] if rows else None,
                last=rows[-1]["latch"] if rows else None, diameter_range_px=ranges,
                quiet=stable(span) if valid else None, rgb_changes=len(changes),
                clock_region_only=clocks, classic_needle_range_deg=angles)


def effect(before, response, tail, press, release):
    """One same-direction transition, possibly animated, held through the last control."""
    prior = [r for r in before if r["published_us"] < press][-2:]
    baseline, observed = diameters(before), diameters(response + tail)
    result = dict(baseline=[witness(r) for r in prior], first_after_press=witness(response[0]),
                  final_delta_px=(observed[len(response)-1] - diameters(prior)[-1]).tolist())
    if np.ptp(np.concatenate((baseline, observed)), axis=0).max() <= JITTER:
        return dict(result, status="unchanged")
    for sign, direction in ((1, "larger"), (-1, "smaller")):
        # Both confirming latches must clear the entire baseline range on each side.
        motion = sign * observed - (sign * baseline).max(axis=0)
        changed = (motion[:len(response)] >= MIN_CHANGE).all(axis=1)
        for i in np.flatnonzero(changed[:-1] & changed[1:]):
            pair = response[i:i+2]
            if not stable(pair):
                continue
            # A continuous ramp can advance just one or two pixels per latch.
            # A pause, reversal or new jump must not be hidden by that exception.
            steps = np.diff(motion[i:i+3], axis=0)
            if i + 2 < len(response) and ((steps > 0) & (steps <= JITTER)).all():
                continue
            result.update(direction=direction, pair=[witness(r) for r in pair],
                          pair_spread_px=np.abs(steps[0]).tolist(),
                          press_to_pair_us=pair[0]["us"] - press,
                          release_to_pair_us=pair[0]["us"] - release)
            # Compare with the running extreme so a slow reversal cannot hide
            # inside a sequence of individually small steps.
            if ((motion[:i] < -JITTER).any()
                    or (np.maximum.accumulate(motion, axis=0) - motion > JITTER).any()
                    or not stable(response[i:] + tail)):
                return dict(result, status="criterion_not_met", reason="reversal_or_second_change")
            if (motion[i:] < MIN_CHANGE).any():
                return dict(result, status="criterion_not_met", reason="change_not_sustained")
            large, small = (pair[0], prior[-1]) if sign == 1 else (prior[-1], pair[0])
            if nested(large, small):
                return dict(result, status="inconclusive", reason="possible_inner_ring")
            return dict(result, status="changed")
    return dict(result, status="criterion_not_met", reason="no_stable_bilateral_change")


def evaluate(requests, windows, samples, missing, edges):
    views = [i for i, r in enumerate(requests) if r.get("key") == "view"]
    if not views:
        return dict(status="not_tested", reason="no_view_request")
    result = dict(status="inconclusive")
    if len(views) != 1 or not 0 < views[0] < len(requests) - 1:
        return dict(result, reason="expected_one_bracketed_view")
    i = views[0]
    controls = requests[i-1:i+2]
    pre, view, post = windows[i-1:i+2]
    if not all(r["instance"] == controls[0]["instance"] and r["seq"] == controls[0]["seq"] + j
               and r["speed_kmh"] == r["tach_rpm"] == 0 and ("key" in r) == (j == 1)
               for j, r in enumerate(controls)):
        return dict(result, reason="expected_same_instance_neutral_view_neutral_at_rest")
    if not edges:
        return dict(result, reason="missing_handler_edges")
    press, release = edges
    if not requests[i]["us"] <= press < release < view["stop_us"]:
        return dict(result, reason="edges_outside_view_or_unordered")
    response = [r for r in samples if press < r["us"] and r["published_us"] < view["stop_us"]]
    result.update(press_us=press, release_us=release, after_press=len(response),
                  after_release=sum(r["us"] > release for r in response),
                  first_latch=response[0]["latch"] if response else None,
                  last_latch=response[-1]["latch"] if response else None)
    if not all(w["full_window"] for w in (pre, view, post)):
        return dict(result, reason="short_window")
    if not all(w["valid"] for w in (pre, view, post)) or len(response) < 2:
        return dict(result, reason="missing_coverage_or_baseline")
    if not pre["quiet"] or not post["quiet"]:
        return dict(result, reason="unstable_control")
    # Inspect also the gaps between commands and the time before processing.
    span = [r for r in samples if pre["baseline"][0] <= r["latch"] and r["us"] < post["stop_us"]]
    check = gaps(span, missing, span[0]["us"], post["stop_us"])
    if not check["continuous"]:
        return dict(result, reason="interrupted_coverage", **check)
    before = [r for r in span if r["us"] <= press]
    if not stable(before):
        return dict(result, reason="movement_before_press")
    tail = [r for r in span if r["us"] > response[-1]["us"]]
    return dict(result, **effect(before, response, tail, press, release))


def analyze(directory, edges=None, idle=None):
    origin, end, requests, events = recording(directory)
    samples, missing, coverage = latches(directory, events, origin, end)
    starts = [r["issued_us"] for r in requests]
    windows = []
    if idle:
        for start in idle:
            if not 0 <= start < end or any(start <= t < start + wheel.WINDOW_US for t in starts):
                raise ValueError("Idle window outside observation or containing a request")
            windows.append(window(samples, missing, start, end))
        outcome = dict(status="not_tested", reason="idle_controls_only")
    else:
        for r, start, stop in zip(requests, starts, starts[1:] + [end]):
            windows.append(dict(seq=r["seq"], key=r.get("key"), **window(samples, missing, start, stop)))
        outcome = evaluate(requests, windows, samples, missing, edges)
    return dict(run=directory.name, clock="CLOCK_MONOTONIC", origin_us=origin, end_us=end,
                scope="A1 geometry only", m15_assessed=False, order=["left", "right"],
                min_change_px=MIN_CHANGE, tolerance_px=JITTER, window_us=wheel.WINDOW_US,
                max_allowed_gap_us=proof.MAX_AGE_US, **coverage, windows=windows, **outcome)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--edges-us", type=int, nargs=2, metavar=("PRESS", "RELEASE"))
    mode.add_argument("--idle-us", type=int, nargs="+", metavar="START")
    args = parser.parse_args()
    try:
        print(json.dumps(analyze(args.directory, args.edges_us, args.idle_us), allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps(dict(status="inconclusive", m15_assessed=False, error=str(error))))
        raise SystemExit(1)
