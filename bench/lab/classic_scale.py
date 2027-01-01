"""Offline SW0088 Classic geometry, independent of the transition verdict.

Run with closed run directories as arguments. The ordinary proof is replayed
for timing, file identity, DMA, command provenance and its original verdict.
Only archived A1 BGRX pixels enter the optical measurement. No command, prior
needle angle or cross-frame reference is used to locate ticks or fit a scale.
All angles are clockwise from right, unwrapped through 360 degrees (B2).

--shadow-evidence adds a separate diagnostic using nearby direct references.
It never fills a missing tick or credits a command in the normal report.
--red-occlusion also compares the red footprint with two bracketing references.
"""
import argparse
from collections import Counter
from functools import cache
import hashlib
import json
from pathlib import Path
import zlib

import numpy as np

if __package__:
    from . import dials, proof, retention
    from .capture import RAW, decode
else:
    import dials, proof, retention
    from capture import RAW, decode


# The printed labels and subdivisions are read in angular order on Classic.
# Their angular coordinates and the breakpoint are deliberately unspecified.
LABELS = {"rpm": tuple(range(0, 8001, 1000)), "kmh": (*range(0, 121, 20), *range(160, 281, 40))}
TICKS = {"rpm": tuple(range(0, 8001, 250)), "kmh": (*range(0, 131, 10), *range(140, 281, 20))}
CENTERS = {"rpm": 374, "kmh": 1544}
NEGATIVES = ("absent", "shifted", "filled", "darkened")


@cache
def annulus(inner, outer):
    y, x = np.ogrid[-310:310, -310:310]
    r = np.hypot(x - .5, y - .5)
    a = 270 + np.degrees(np.arctan2(x - .5, .5 - y))
    i, j = np.where((r >= inner) & (r < outer) & (a >= 134) & (a < 406))
    order = np.argsort(a[i, j])
    i, j = i[order], j[order]
    return i + 60, j - 310, a[i, j], r[i, j]


def rim(frame, center):
    y, x, a, r = annulus(296, 306)
    lit = frame[y, x + center, 1] > 115
    count = np.histogram(a[lit], np.arange(135, 406, 10))[0]
    if count.min() < 200 or count.max() > 350:
        return None
    design = np.c_[2*x[lit] - 1, 2*y[lit] - 741, np.ones(lit.sum())]
    dx, dy, bias = np.linalg.lstsq(design, r[lit]**2, rcond=None)[0]
    radius = np.sqrt(bias + dx*dx + dy*dy)
    if max(abs(dx), abs(dy)) >= .25 or abs(radius - 301) > .5:
        return None
    return [round(float(z), 4) for z in (center + .5 + dx, 370.5 + dy, radius)]


def needle(frame, center):
    y, x, a, r = annulus(151, 261)
    red, green, blue = frame[y, x + center, 2::-1].astype(np.int16).T
    weight = red - np.maximum(blue, green)
    keep = (red >= 100) & (weight > 75)
    if keep.sum() < 210 or np.ptp(a[keep]) > 6:
        return None
    band = ((r[keep] - 151) // 22).astype(int)
    if np.bincount(band, minlength=5).min() < 32:
        return None
    means = np.bincount(band, weight[keep] * a[keep]) / np.bincount(band, weight[keep])
    if np.ptp(means) > .35:
        return None
    return dict(angle_deg=float(np.average(a[keep], weights=weight[keep])),
                band_span_deg=float(np.ptp(means)))


def majors(axis, angle, radius, red, green, shaft):
    """Find broad white marks. One can be hidden where the shaft crosses."""
    lit = np.flatnonzero(red >= 135)
    observed = []
    for group in np.split(lit, np.flatnonzero(np.diff(angle[lit]) > .45) + 1):
        if not 42 <= len(group) <= 80 or green[group].mean() < 130:
            continue
        a, r = angle[group], radius[group]
        if np.ptp(a) > 1.3 or r.min() < 269 or r.max() >= 282 or len(set(r.astype(int))) < 11:
            continue
        value = float(np.average(a, weights=red[group] - 80))
        # Ignore the separate OFF mark and all possibly shaded printed ticks.
        if value > 142 and abs(value - shaft) > 2.6:
            observed.append(value)
    labels = np.array(LABELS[axis])
    if len(labels) == len(observed) + 1:
        labels = np.delete(labels, np.searchsorted(observed, shaft))
    if len(labels) != len(observed):
        return None
    return labels, np.array(observed)


def fit(labels, angles, speed):
    """Compare one line with a free continuous hinge, with >=3 labels per side."""
    def line(x, y):
        return np.linalg.lstsq(np.c_[np.ones(len(x)), x], y, rcond=None)[0]

    def rms(delta):
        return float(np.sqrt(np.mean(delta**2)))

    intercept, slope = line(labels, angles)
    error = rms(intercept + labels*slope - angles)
    model = dict(intercept_deg=float(intercept), slope=float(slope), rms_deg=error,
                 single_rms_deg=error, break_kmh=None)
    if not speed:
        return model
    # Within each interval the optimum is the intersection of the two OLS
    # lines or a constrained solution at a boundary (a printed label).
    candidates = set(labels[2:-2].astype(float))
    for split in range(3, len(labels) - 2):
        u, v = line(labels[:split], angles[:split])
        w, z = line(labels[split:], angles[split:])
        if abs(v - z) > 1e-8:
            at = (w - u) / (v - z)
            if labels[split - 1] < at < labels[split]:
                candidates.add(at)
    for at in sorted(candidates):
        design = np.c_[np.ones(len(labels)), labels, np.maximum(labels - at, 0)]
        params = np.linalg.lstsq(design, angles, rcond=None)[0]
        error = rms(design @ params - angles)
        if error < model["rms_deg"] and error + .01 < model["single_rms_deg"]:
            u, v, change = params
            model.update(intercept_deg=float(u), slope=float(v), upper_slope=float(v + change),
                         break_kmh=float(at), rms_deg=error)
    return model


def predict(model, value):
    angle = model["intercept_deg"] + model["slope"] * value
    at = model["break_kmh"]
    if at is not None and value > at:
        angle += (value - at) * (model["upper_slope"] - model["slope"])
    return angle


def sector(angles, center, width):
    return slice(*np.searchsorted(angles, [center - width, center + width]))


def shadow(angles, radius, rgb, target, colored):
    """Local contrast on the dimmed source itself. This is diagnostic only."""
    def patch(at):
        region = sector(angles, at, .5)
        bins = radius[region].astype(int) - 270
        valid = (bins >= 0) & (bins < 11)
        return angles[region][valid] - at, bins[valid], rgb[region][valid]

    delta, bands, sample = patch(target)
    background = max(patch(target + shift)[2][:, 0].max() for shift in (-3, 3))
    red = sample[:, 0]
    tops, bottoms = np.zeros(11), np.full(11, 255.)
    np.maximum.at(tops, bands, red)
    np.minimum.at(bottoms, bands, red)
    lit = red >= background + 8
    if np.bincount(bands[lit], minlength=11).min() < 2 or np.mean(tops - bottoms) < 20:
        return None
    tint = np.mean((red[lit] - sample[lit, 1]) / red[lit])
    if (colored and tint < .6) or (not colored and abs(tint) > .2):
        return None
    offset = float(np.average(delta, weights=np.maximum(0, red - background)))
    if abs(offset) > .18:
        return None
    return dict(offset_deg=offset, min_peak=int(min(tops)), side_max=int(background),
                min_contrast=int(min(tops) - background), bands=11)


def controls(frame, axis, shaft, weak):
    """Re-run the entire dial reader, including the direct-tick path."""
    y, x, angles, radius = annulus(266, 285)
    target = weak["target_deg"]
    zone = (abs(angles - target) < .5) & (radius >= 270) & (radius < 281)
    row, col = y[zone], x[zone] + CENTERS[axis]
    original = frame[row, col, :3]
    shift = 3 if target > shaft else -3
    dy, dx = np.rint(shift * np.array([np.cos(np.radians(target)), -np.sin(np.radians(target))])).astype(int)
    rejected = {}
    for kind in NEGATIVES:
        altered = frame.copy()
        if kind in ("absent", "shifted"):
            altered[row, col, :3] = weak["side_max"]
            if kind == "shifted":
                altered[row + dy, col + dx, :3] = original
        elif kind == "filled":
            altered[row, col, :3] = original[np.argmax(original[:, 2])]
        else:
            altered[row, col, :3] = original // 4
        measured = dial(altered, axis)
        rejected[kind] = measured is None or weak["value"] in measured["missing"]
    return rejected


def dial(frame, axis):
    center = CENTERS[axis]
    circle = rim(frame, center)
    pointer = needle(frame, center) if circle else None
    if not pointer:
        return None
    shaft = pointer["angle_deg"]
    y, x, a, r = annulus(266, 285)
    rgb = frame[y, x + center, 2::-1].astype(float)
    tip = (abs(a - shaft) <= .65) & (rgb[:, 0] > 135) & (rgb[:, 0] - rgb[:, 1] > 90)
    if len(set(r[tip].astype(int))) != 19:
        return None
    pts = majors(axis, a, r, rgb[:, 0], rgb[:, 1], shaft)
    if not pts:
        return None
    labels, angles = pts
    model = fit(labels, angles, axis == "kmh")
    if (model["rms_deg"] > .15 or min(model["slope"], model.get("upper_slope", 1)) <= 0
            or abs(predict(model, 0) - 145) > .5 or abs(predict(model, LABELS[axis][-1]) - 395) > .5):
        return None
    result = dict(**pointer, rim_xy_radius=circle, fit=model, labels=labels.tolist(),
                  label_angles_deg=angles.tolist(), occluded=[], shadows=[], missing=[])
    errors = []
    for value in TICKS[axis]:
        target = predict(model, value)
        distance = abs(shaft - target)
        if distance <= 1.05:
            result["occluded"].append(value)
            continue
        colored = axis == "kmh" and value in (30, 50, 130)
        region = sector(a, target, .65)
        reds, greens, _ = rgb[region].T
        ink = (reds >= 135) & (abs(a[region] - shaft) > .65)
        radii = r[region][ink]
        middle = (abs(a[region] - target) < .5) & (r[region] >= 270) & (r[region] < 281)
        if (20 <= ink.sum() <= 80 and radii.min() >= 269 and radii.max() < 282
                and len(set(np.clip(radii.astype(int), 270, 280))) == 11
                and np.ptp(reds[middle]) > 8
                and (greens[ink].mean() < 100) == colored):
            error = float(np.average(a[region][ink], weights=reds[ink] - 80) - target)
            if abs(error) <= .25:
                errors.append(error)
                continue
        weak = shadow(a, r, rgb, target, colored) if distance <= 2.6 else None
        if weak:
            result["shadows"].append(dict(value=value, target_deg=target, **weak))
        else:
            result["missing"].append(value)
    result.update(direct=len(errors), max_direct_error_deg=max(map(abs, errors), default=None))
    return result


def _pixels(directory, record):
    data = decode(directory / record["file"])
    if hashlib.sha256(data).hexdigest() != record["sha256"] or zlib.crc32(data) != record["crc32"]:
        raise ValueError(f"Archive changed after A1 verification: {record['file']}")
    return data


def geometry(directory, record):
    """Reopen only a raw archive that the timing audit bound to a latch."""
    data = _pixels(directory, record)
    frame = np.frombuffer(data, np.uint8).reshape((720, 1920, 4))
    dials = {axis: dial(frame, axis) for axis in CENTERS}
    for axis, reading in dials.items():
        if reading:
            for weak in reading["shadows"]:
                weak["negative_rejected"] = controls(frame, axis, reading["angle_deg"], weak)
                if not all(weak["negative_rejected"].values()):
                    reading["missing"].append(weak["value"])
    return dict(file=record["file"], sha256=record["sha256"],
                latches=[p["latch"] for p in record["presentations"]],
                **dials)


def movement(window, axis):
    """Count only adjacent measured positions and preserve any missing interval."""
    changes, gaps = [], []
    for (p, before), (q, after) in zip(window, window[1:]):
        if (q["latch"] != p["latch"] + 1 or not 0 < q["us"] - p["us"] <= proof.MAX_AGE_US
                or not before.get(axis) or not after.get(axis)):
            gaps.append([p["latch"], q["latch"]])
            continue
        step = after[axis]["angle_deg"] - before[axis]["angle_deg"]
        if step:
            changes.append((q["latch"], step))
    return dict(positive_steps=sum(x > 0 for _, x in changes),
                negative_steps=sum(x < 0 for _, x in changes), gaps=gaps,
                first_change=changes[0][0] if changes else None,
                last_change=changes[-1][0] if changes else None,
                max_step_deg=max((abs(x) for _, x in changes), default=0))


def command_view(samples, cmd):
    """The last measurable position describes the pixels, not cause or stability."""
    terminal = cmd["terminal"]
    row = dict(seq=cmd["seq"], expected=cmd["expected"], strict_transition=cmd["status"],
               strict_terminal=terminal["status"], strict_terminal_latches=terminal.get("latches"),
               strict_terminal_us=terminal.get("duration_us"), issued_us=cmd["issued_us"],
               ack_us=cmd["ack_us"], last_observed=None)
    if cmd["ack_us"] is None or cmd["status"] == "missing_or_inconsistent_kss":
        return row
    stop = terminal.get("window_end_us")
    if stop is None:
        return row
    window = [(p, f) for p, f in samples if cmd["issued_us"] <= p["us"] and p["published_us"] < stop]
    if not window or window[-1][0]["us"] <= cmd["ack_us"]:
        return row
    # A pre-command latch published after issue still belongs to the physical
    # motion series. It cannot certify a pre-command publication or a response.
    prior = [(p, f) for p, f in samples if p["us"] < cmd["issued_us"]]
    if prior:
        anchor = prior[-1][0]
        row["motion_anchor"] = dict(latch=anchor["latch"], us=anchor["us"],
                                    published_us=anchor["published_us"],
                                    crosses_issue=anchor["published_us"] >= cmd["issued_us"])
    row["movement"] = {axis: movement(prior[-1:] + window, axis) for axis in CENTERS}
    p, f = window[-1]
    if not all(f.get(axis) and not f[axis]["missing"] for axis in CENTERS):
        return row
    tail = []
    for q, other in reversed(window):
        if (q["us"] <= cmd["ack_us"] or other is not f
                or tail and (tail[-1]["latch"] != q["latch"] + 1
                             or tail[-1]["us"] - q["us"] > proof.MAX_AGE_US)):
            break
        tail.append(q)
    last = dict(latch=p["latch"], file=f["file"], sha256=f["sha256"], repeated_latches=len(tail),
                first_identical_us_after_issue=tail[-1]["us"] - cmd["issued_us"],
                last_latch_to_boundary_us=stop - p["us"])
    for axis, value in cmd["expected"].items():
        angle = f[axis]["angle_deg"]
        expected = predict(f[axis]["fit"], value)
        last[axis] = dict(angle_deg=angle, expected_deg=expected, error_deg=angle - expected)
    row["last_observed"] = last
    return row


def summary(frames):
    speed = [f["kmh"]["fit"] for f in frames if f["kmh"]]
    extent = {}
    for key in ("break_kmh", "slope", "upper_slope", "rms_deg", "single_rms_deg"):
        values = [m[key] for m in speed if m.get(key) is not None]
        extent[key] = [min(values), max(values)] if values else None
    weak = [(f, s) for f in frames for k in CENTERS if f[k] for s in f[k]["shadows"]]
    negative = Counter(k for _, s in weak for k, rejected in s["negative_rejected"].items() if rejected)
    return dict(distinct_raw=len(frames), both_dials=sum(all(f[k] for k in CENTERS) for f in frames),
                incomplete_ticks=[f["file"] for f in frames if any(f[k] and f[k]["missing"] for k in CENTERS)],
                speed_fit_range=extent, no_hinge=sum(m["break_kmh"] is None for m in speed),
                shadow_ticks=len(weak), shadow_latches=sorted({n for f, _ in weak for n in f["latches"]}),
                shadow_min_contrast=min((s["min_contrast"] for _, s in weak), default=None),
                negative_attempts_per_type=len(weak), negative_rejected=dict(negative))


def _shadow_window(samples, index, command):
    """Only contiguous, post-ACK samples from the same command, in either direction."""
    target, _ = samples[index]
    start, stop = command["ack_us"], command["terminal"]["window_end_us"]
    for step in (-1, 1):
        previous = target
        for i in range(index + step, len(samples) if step > 0 else -1, step):
            pub, frame = samples[i]
            left, right = (previous, pub) if step > 0 else (pub, previous)
            span = max(target["published_us"], pub["published_us"]) - min(target["us"], pub["us"])
            if (right["latch"] != left["latch"] + 1 or right["us"] <= left["published_us"]
                    or not start < pub["us"] <= pub["published_us"] < stop
                    or not 0 < span <= proof.MAX_AGE_US):
                break
            previous = pub
            if frame["classic_rims"] and frame["graduated"]:
                yield span, pub, frame


def _unique_shadow(hits):
    """Require agreement on the inferred mark and an unambiguous closest pair."""
    if not hits:
        return False
    span, _, _, first = hits[0]
    fields = ("instrument", "value", "angle", "reference_angle_deg")
    return all(other_span > span and all(result[k] == first[k] for k in fields)
               for other_span, _, _, result in hits[1:])


def _red_center(angles, bgr):
    """Measure red dominance without dividing by the shadow transmission."""
    def weight(pixels):
        blue, green, red = pixels.T
        return (red - green - blue) / np.maximum(pixels.sum(axis=1), 1)

    w = weight(bgr)
    step = np.array([1., 1., -1.])
    low, high = (weight(np.clip(bgr + sign*step, 0, 255)) for sign in (1, -1))
    if low.min() <= 0:
        return None
    center = np.average(angles, weights=w)
    # Bound the centroid change on this fixed support under a one-level
    # perturbation per channel. This is not a camera or a model error bar.
    error = np.sum(abs(angles-center) * np.maximum(w-low, high-w)) / low.sum()
    return float(center), float(error)


def _red_patch(observed, clear, angles, radii, target):
    """Require the very same foreground and background, including the margins."""
    masks = [p[:, 2] > p[:, 0] + p[:, 1] for p in (observed, clear)]
    mask = masks[0]
    if not np.array_equal(*masks) or not dials.MIN_TICK_AREA <= mask.sum() <= 80:
        return None
    interior = mask & (radii >= 270) & (radii < 281)
    bands = np.bincount(radii[interior].astype(int) - 270, minlength=11)
    if bands.min() < 2 or not mask[clear[:, 2] >= dials.TICK_RED].all():
        return None
    sample, reference = (_red_center(angles[mask], p[mask]) for p in (observed, clear))
    if not sample or not reference:
        return None
    angle, error = sample
    other, other_error = reference
    if (abs(angle - target) + error > .25
            or abs(angle - other) + error + other_error > .05):
        return None
    return dict(angle_deg=angle, fixed_mask_bound_deg=error, reference_deg=other,
                reference_bound_deg=other_error, red_pixels=int(mask.sum()), bands=bands.tolist(),
                safe_pixels=len(mask), raw_bright=int((observed[:, 2] >= dials.TICK_RED).sum()),
                clear_bright=int((clear[:, 2] >= dials.TICK_RED).sum()))


def _red_bracket(data, pub, hits, pixels, source, used):
    """Check the nearest qualifying frame on each side without searching for a better fit."""
    before = next((h for h in hits if h[1]["latch"] < pub["latch"]), None)
    after = next((h for h in hits if h[1]["latch"] > pub["latch"]), None)
    if not before or not after:
        return dict(status="one_sided")
    pair = (before, after)
    span = after[1]["published_us"] - before[1]["us"]
    out = dict(status="unconfirmed", span_us=span, references=[source(p, f) for _, p, f, _ in pair])
    if not 0 < span <= proof.MAX_AGE_US:
        return dict(out, status="span_exceeded")
    if any(f["sha256"] in used for _, _, f, _ in pair):
        return dict(out, status="reused_reference")
    current = np.frombuffer(data, np.uint8).reshape((720, 1920, 4))
    model = dial(current, "kmh")
    result = hits[0][3]
    if not model or model["missing"] or len(model["shadows"]) != 1:
        return dict(out, status="no_independent_shadow")
    weak, = model["shadows"]
    if weak["value"] != result["value"] or not all(controls(current, "kmh", model["angle_deg"], weak).values()):
        return dict(out, status="control_failed")
    target = weak["target_deg"]
    if np.prod([m["reference_needle_deg"] - target for _, _, _, m in pair]) >= 0:
        return dict(out, status="same_side")
    y, x, angles, radii = annulus(266, 285)
    window = abs(angles - target) < dials.SHADOW_HALF_WIDTH
    y, x, angles, radii = y[window], x[window] + CENTERS["kmh"], angles[window], radii[window]
    safe = (abs(angles - model["angle_deg"]) > .75) & (abs(angles - result["needle_deg"]) > .75)
    left, right = (np.frombuffer(pixels(f), np.uint8).reshape(720, 1920, 4)[y, x, :3].astype(float)
                   for _, _, f, _ in pair)
    if not np.array_equal(left, right) or np.any(left[~safe, 2] >= dials.TICK_RED):
        return dict(out, status="unclear_reference")
    reading = _red_patch(current[y, x, :3].astype(float)[safe], left[safe], angles[safe], radii[safe], target)
    if not reading or abs(reading["angle_deg"] - result["angle"]) + reading["fixed_mask_bound_deg"] > .05:
        return dict(out, status="color_mismatch")
    used.update(f["sha256"] for _, _, f, _ in pair)
    return dict(out, status="consistent", fitted_target_deg=target, window_pixels=len(angles),
                excluded_clear_red=int((left[~safe, 2] > left[~safe, :2].sum(axis=1)).sum()), **reading)


def _shadow_report(directory, strict, *, red_occlusion=False):
    """Inspect raw publications from the current proof, never a saved QA report."""
    origin = strict["origin_us"]
    if (strict["run"] != directory.name or strict["evidence"] != "lifecycle" or strict["issues"]
            or proof.load(directory / "experiment.json")["args"]["name"] != directory.name):
        raise ValueError("Shadow evidence requires a consistent closed recording")
    published = {p["frame"]: p for p in proof.load(directory / "published.json")}
    samples = sorted(((p, f) for f in strict["frames"] for p in f["presentations"]),
                     key=lambda row: row[0]["latch"])
    # The strict proof already verified the plane, DMA and CRC. A file may
    # have been stored earlier. Bind time to the actual verified publication.
    seen, bound = set(), set()
    for pub, frame in samples:
        row = published.get(pub["publication_frame"])
        if (not row or row["sha256"] != frame["sha256"] or row["category"] != "HYBRID" or row["plane"] != "A1"
                or row["monotonic_us"] != origin + pub["metadata_us"]
                or row["host_us"] != origin + pub["published_us"]
                or not 0 <= pub["us"] < pub["plane_us"] <= pub["metadata_us"] <= pub["published_us"]
                or pub["latch"] in seen or pub["publication_frame"] in bound):
            raise ValueError("Ambiguous or foreign shadow publication")
        seen.add(pub["latch"])
        bound.add(pub["publication_frame"])

    def pixels(frame):
        name = frame["file"]
        match = RAW.fullmatch(name.removesuffix(".zlib"))
        if (not match or match[1] != "live" or int(match[2]) != frame["file_frame"]
                or published.get(frame["file_frame"], {}).get("sha256") != frame["sha256"]):
            raise ValueError("Unbound shadow archive")
        with retention.reader(directory / name):
            return _pixels(directory, frame)

    def source(pub, frame):
        return dict(file=frame["file"], sha256=frame["sha256"], crc32=frame["crc32"], **pub)

    observations, references, used = {}, {}, set()
    rows = []
    for index, (pub, frame) in enumerate(samples):
        if frame["graduated"] or not frame["classic_rims"] or not all(frame["observed"].values()):
            continue
        missing = {axis: [value for value in TICKS[axis] if value != dial["occluded"]
                          and not any(mark["value"] == value for mark in dial["ticks"])]
                   for axis, dial in frame["scales"].items() if not dial["verified"]}
        out = dict(observation=source(pub, frame), missing_ticks=missing, status="no_reference")
        rows.append(out)
        digest = frame["sha256"]
        if digest in observations:
            out.update(status="repeated_observation", first_latch=observations[digest])
            continue
        observations[digest] = pub["latch"]
        commands = [c for c in strict["commands"] if c["ack_us"] is not None
                    and c["status"] != "missing_or_inconsistent_kss"
                    and c["ack_us"] < pub["us"] and pub["published_us"] < c["terminal"].get("window_end_us", 0)]
        if len(commands) != 1 or not frame["file"].startswith("live-"):
            out.update(status="unverified_window")
            continue
        command, = commands
        out["seq"] = command["seq"]
        data = pixels(frame)
        candidates = sorted(_shadow_window(samples, index, command), key=lambda r: r[0])
        hits, tried = [], {digest}
        for span, other, ref in candidates:
            if ref["sha256"] in tried or not ref["file"].startswith("live-"):
                continue
            tried.add(ref["sha256"])
            result = dials.shadow_evidence(data, pixels(ref))
            if result is not None:
                hits.append((span, other, ref, result))
        out.update(distinct_candidates=len(tried)-1, matches=len(hits))
        if not hits:
            continue
        if not _unique_shadow(hits):
            out.update(status="ambiguous")
            continue
        # Never promote another match to replace a reference already counted.
        span, other, ref, result = hits[0]
        out.update(reference=source(other, ref), span_us=span)
        if ref["sha256"] in references:
            out.update(status="repeated_reference", first_latch=references[ref["sha256"]])
            continue
        references[ref["sha256"]] = pub["latch"]
        out.update(status="inferred", measurement=result)
        if red_occlusion and result["instrument"] == "kmh" and result["value"] in (30, 50, 130):
            out["red_occlusion"] = _red_bracket(data, pub, hits, pixels, source, used)
    report = dict(scope="Diagnostic only. Unique BGRX pairs within one continuous command window.",
                  max_span_us=proof.MAX_AGE_US, counts=dict(Counter(r["status"] for r in rows)),
                  observations=rows)
    if red_occlusion:
        counts = Counter(r["red_occlusion"]["status"] for r in rows if "red_occlusion" in r)
        report["red_occlusion"] = dict(
            scope="Only inferred red speed ticks. Exact red mask outside the needle fringe. "
                  "Bounds cover one BGR level per channel on the fixed mask only.",
            attempted=sum(counts.values()), counts=dict(counts))
    return report


def analyze(directory, *, shadow_evidence=False, red_occlusion=False):
    if shadow_evidence or red_occlusion:
        retention.check_run(directory)
    strict = proof.analyze(directory)
    frames, samples, skipped = [], [], []
    for record in strict["frames"]:
        if not record["presentations"]:
            continue
        if record["file"].startswith("live-"):
            frame = geometry(directory, record)
            frames.append(frame)
        else:
            skipped.append(record["file"])
            frame = {}
        samples.extend((pub, frame) for pub in record["presentations"])
    samples.sort(key=lambda pair: pair[0]["latch"])
    commands = [command_view(samples, c) for c in strict["commands"]]
    continuity = {key: strict[key] for key in ("passed", "p57", "verified_latches", "unverified_latches",
                                              "rejected_publications", "terminal_states", "issues")}
    continuity["matched"] = sum(c["passed"] for c in strict["commands"])
    continuity["total"] = len(commands)
    result = dict(run=directory.name, scenario=strict["scenario"], origin_us=strict["origin_us"],
                  end_us=strict["end_us"], strict_proof=continuity, geometry=summary(frames),
                  skipped_non_raw=skipped, commands=commands, frames=frames)
    if shadow_evidence or red_occlusion:
        result["shadow_evidence"] = _shadow_report(directory, strict, red_occlusion=red_occlusion)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shadow-evidence", action="store_true", help="Report inferred ticks separately")
    parser.add_argument("--red-occlusion", action="store_true",
                        help="Include shadow evidence and check red ticks against both neighboring sides")
    parser.add_argument("directories", type=Path, nargs="+")
    args = parser.parse_args()
    report = dict(clock="CLOCK_MONOTONIC", units="host microseconds from origin, clockwise degrees from right",
                  source="HYBRID / A1, SW0088 Classic, synthetic input",
                  scope="Geometry only. The original strict proof alone decides transition and terminal status.",
                  uncertainty="One tangential pixel at r=275 spans 0.208 degrees. Fit residuals are not accuracy.",
                  negatives="Whole dial re-read after background, 3 px tangential shift, peak fill, quarter light.",
                  code_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  runs=[analyze(root, shadow_evidence=args.shadow_evidence, red_occlusion=args.red_occlusion)
                        for root in args.directories])
    print(json.dumps(report, indent=2, allow_nan=False))
