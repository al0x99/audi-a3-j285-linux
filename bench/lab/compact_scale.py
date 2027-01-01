"""Compare SW0088 compact and large Classic graduations on closed A1 runs.

Run with one or more Linux run directories, e.g. .local-mmi/linux/runs/L093.
Both rim fits, connected components and directed shaft fits use BGRX pixels
only (A37). The Classic labels are a hypothesis, especially on the unlabelled
compact speed scale. Never feed an expected angle or command into a fit.
The dynamic report compares observed terminal angles against measured compact
marks only. It also checks the fourteen-command compact scenario independently.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
from zlib import crc32

import numpy as np
from scipy import ndimage

if __package__:
    from . import classic_scale, dials, proof, wheel_geometry
else:
    import classic_scale, dials, proof, wheel_geometry


# Outer and inner bounding boxes, approximate centers and tick annulus (A37).
VIEWS = {
    "classic": ((608, 548), (330, 297), (374.5, 1544.5), 370.5, (266, 285)),
    "transition": ((425, 383), (234, 211), (341.4, 1577.6), 453.9, (183, 199)),
    "compact": ((310, 279), (174, 156), (320.5, 1598.5), 506.5, (131, 145)),
}
AXES = ("rpm", "kmh")
REFERENCE_LEVELS = {"rpm": (2200, 3300), "kmh": (72, 118, 120, 122, 130, 140)}
THRESHOLDS = (110, 120, 130, 135, 145, 155, 165, 175)
TICK_LIMIT = .25


def degrees(x, y):
    return 90 + (np.degrees(np.arctan2(y, x)) - 90) % 360


def circle(x, y):
    cx, cy = x.mean(), y.mean()
    u, v = x - cx, y - cy
    design = np.c_[2*u, 2*v, np.ones(len(x))]
    a, b, k = np.linalg.lstsq(design, u*u + v*v, rcond=None)[0]
    return cx + a, cy + b, np.sqrt(k + a*a + b*b)


def geometry(rims):
    if rims:
        for view, ((width, _), _, centers, cy, _) in VIEWS.items():
            if all(max(abs(w - width), abs(x - cx), abs(y - cy)) <= 2
                   for (w, x, y), cx in zip(rims, centers, strict=True)):
                return view
    return "unknown"


def shaft(x, y, radius, angle, r, ink, annulus):
    """Require one radial direction across eight bands, continuing through the tip."""
    edges = np.linspace(.53*r, .86*r, 9)
    mask = ink & (radius >= edges[0]) & (radius < edges[-1])
    counts = np.histogram(radius[mask], edges)[0]
    if counts.min() < 3:
        return None
    points = np.stack((x[mask], y[mask]))
    axis = np.linalg.eigh(points @ points.T)[1][:, -1]
    axis *= np.sign(axis @ points.mean(axis=1))
    theta = degrees(*axis)
    offsets = angle[mask] - theta
    means = np.histogram(radius[mask], edges, weights=offsets)[0] / counts
    if (np.max(abs(offsets)) > 3.5 or np.max(abs(means)) > .35
            or np.any((radius[mask] > .785*r) & (abs(offsets) > 1.8))):
        return None
    lo, hi = annulus
    tip = ink & (radius >= lo) & (radius < hi) & (abs(angle - theta) < 1.5)
    if len(np.unique(radius[tip].astype(int))) != hi - lo or abs(angle[tip].mean() - theta) > .25:
        return None
    return dict(angle_deg=float(theta), bands=counts.tolist(), tip_deg=float(angle[tip].mean()))


def components(red, green, radius, angle, band, threshold):
    lit = band & (red >= threshold)
    labels, _ = ndimage.label(lit, np.ones((3, 3)))
    group = labels[lit]
    area = np.bincount(group)
    mass = red[lit] - 80
    angles = np.bincount(group, angle[lit] * mass) / np.maximum(1, np.bincount(group, mass))
    colored = np.bincount(group, green[lit]) < 100 * area
    distance = radius[lit]
    marks = []
    for i in np.flatnonzero(area >= 3):
        radii = distance[group == i]
        marks.append(dict(angle_deg=float(angles[i]), red=bool(colored[i]), pixels=int(area[i]),
                          bands=len(np.unique(radii.astype(int))),
                          radius_px=float((radii.min() + radii.max()) / 2)))
    return sorted(marks, key=lambda mark: mark["angle_deg"])


def calibrate(axis, marks, needle):
    """Associate by order and colour only, holding the red 130 out of the fit."""
    clear = [m for m in marks if abs(m["angle_deg"] - needle) > 2]
    labels = list(classic_scale.TICKS[axis])
    if axis == "rpm":
        labels.insert(0, "OFF")
    excluded = []
    if len(clear) == len(labels) - 1:
        index = sum(m["angle_deg"] < needle for m in clear)
        excluded.append(labels.pop(index))
    if (len(clear) != len(labels) or len(marks) - len(clear) != 1
            or any(m["red"] != (v in (30, 50, 130)) or m["bands"] < 9 or m["pixels"] < 10
                   for v, m in zip(labels, clear))):
        return None
    points = {v: m for v, m in zip(labels, clear) if v != "OFF"}
    values = np.array([v for v in points if v != 130])
    angles = np.array([points[v]["angle_deg"] for v in values])
    fit = classic_scale.fit(values, angles, axis == "kmh")
    # A missing remote tick is not an occlusion. Do not shift all subsequent labels.
    if (excluded and excluded[0] != "OFF"
            and abs(classic_scale.predict(fit, excluded[0]) - needle) > 2):
        return None
    model = dict(dials._models()[axis][1])
    ticks = [dict(label=v, **m, classic_model_deg=model[v],
                  minus_classic_model_deg=m["angle_deg"] - model[v]) for v, m in points.items()]
    outliers = [t["label"] for t in ticks if abs(t["minus_classic_model_deg"]) > TICK_LIMIT]
    radius = median(m["radius_px"] for m in points.values())
    return dict(ticks=ticks, excluded_near_needle=excluded,
                off_mark_deg=clear[0]["angle_deg"] if labels[0] == "OFF" else None,
                fit=fit, outside_classic_tolerance=outliers,
                below_classic_area=sum(m["pixels"] < dials.MIN_TICK_AREA for m in points.values()),
                median_tick_radius_px=radius, tangential_pixel_deg=float(np.degrees(np.arctan(1 / radius))))


def split_tick(axis, marks, needle, angle, band, ink, blue, green, red):
    """Distinguish a separate white graduation from a split or forked red tip."""
    near = [m for m in marks if abs(m["angle_deg"] - needle) <= 2]
    if len(near) != 2 or near[0]["red"] == near[1]["red"]:
        return None
    tip, tick = sorted(near, key=lambda m: not m["red"])
    if (tip["bands"] != 14 or abs(tip["angle_deg"] - needle) > TICK_LIMIT
            or not 10 <= tick["pixels"] <= 35 or tick["bands"] < 9):
        return None
    # Require two disjoint components of uniform colour, not two centroids
    # from a clipped sector. Both pixel counts must match the full annulus.
    local = band & (red >= dials.TICK_RED) & (abs(angle - needle) < 3)
    white = local & (np.minimum(blue, green) >= 100) & ~ink
    shaft = local & ink
    regions, count = ndimage.label(local, np.ones((3, 3)))
    if (int(local.sum()) != tip["pixels"] + tick["pixels"]
            or int(white.sum()) != tick["pixels"] or int(shaft.sum()) != tip["pixels"]
            or count != 2 or np.ptp(regions[white]) != 0 or np.ptp(regions[shaft]) != 0):
        return None
    # Keep the entire two-degree exclusion. Re-establish the hidden label
    # using only the other marks. The nearby white pixels never set the scale.
    scale = calibrate(axis, [m for m in marks if m is not tick], needle)
    if not scale or len(scale["excluded_near_needle"]) != 1:
        return None
    label, = scale["excluded_near_needle"]
    if label in ("OFF", 30, 50, 130):
        return None
    expected = classic_scale.predict(scale["fit"], label)
    if (abs(tick["angle_deg"] - expected) > TICK_LIMIT
            or abs(tick["angle_deg"] - dict(dials._models()[axis][1])[label]) > TICK_LIMIT):
        return None
    scale["separate_excluded_tick"] = dict(label=label, tick=tick, tip=tip, fit_deg=expected)
    return scale


def midpoint(marks, start, stop):
    # Follow the local white/red/white triplet even if the global count
    # stays constant while components split or vanish elsewhere.
    triplet = [m for m in marks if start <= m["angle_deg"] <= stop]
    if [m["red"] for m in triplet] != [False, True, False]:
        return None
    left, red, right = triplet
    delta = red["angle_deg"] - (left["angle_deg"] + right["angle_deg"]) / 2
    return dict(components=len(marks), red_index=marks.index(red), offset_deg=delta,
                tangential_px=float(np.radians(delta) * red["radius_px"]))


def dial(frame, view, axis):
    outer, inner, centers, cy, annulus = VIEWS[view]
    cx = centers[AXES.index(axis)]
    half = outer[0] // 2 + 4
    left, top = int(cx) - half, int(cy) - half
    roi = frame[top:top+2*half, left:left+2*half, :3]
    blue, green, red = roi.astype(np.int16).transpose(2, 0, 1)
    labels, _ = ndimage.label(green > 115, np.ones((3, 3)))
    objects = ndimage.find_objects(labels)
    candidates = [i for i, (ys, xs) in enumerate(objects, 1)
                  if max(abs(xs.stop - xs.start - outer[0]), abs(ys.stop - ys.start - outer[1])) <= 2]
    if len(candidates) != 1:
        return None
    y, x = np.nonzero(labels == candidates[0])
    a, b, r = circle(x, y)
    y, x = np.nonzero(green > 115)
    rim = abs(np.hypot(x - a, y - b) - r) < .012*r + .15
    if rim.sum() < outer[0]:
        return None
    a, b, r = circle(x[rim], y[rim])
    if max(abs(left + a - cx), abs(top + b - cy)) > 2:
        return None
    inside = abs(np.hypot(x - a, y - b) - (inner[0]/2 - 1)) < 4
    if not inside.any():
        return None
    dims = [int(np.ptp(v[inside]) + 1) for v in (x, y)]
    if any(abs(u - v) > 2 for u, v in zip(inner, dims)):
        return None
    y, x = np.indices(red.shape)
    x, y = x - a, y - b
    radius, angle = np.hypot(x, y), degrees(x, y)
    sector = (angle >= 130) & (angle <= 410)
    ink = sector & (red > 105) & (red - np.maximum(blue, green) > 65)
    needle = shaft(x, y, radius, angle, r, ink, annulus)
    band = sector & (radius >= annulus[0]) & (radius < annulus[1])
    marks = components(red, green, radius, angle, band, dials.TICK_RED)
    scale = calibrate(axis, marks, needle["angle_deg"]) if needle else None
    if view == "compact" and needle and scale is None:
        scale = split_tick(axis, marks, needle["angle_deg"], angle, band, ink, blue, green, red)
    ys, xs = objects[candidates[0] - 1]
    result = dict(center_px=[float(left + a), float(top + b)], radius_px=float(r),
                  outer_size_px=[xs.stop - xs.start, ys.stop - ys.start], inner_size_px=dims,
                  needle=needle, scale=scale)
    if scale is None:
        result["unassigned_components"] = marks
    elif axis == "kmh":
        seen = {t["label"]: t["angle_deg"] for t in scale["ticks"]}
        if {120, 130, 140} <= seen.keys():
            result["red_130_midpoint"] = {
                str(t): midpoint(components(red, green, radius, angle, band, t), seen[120] - 3, seen[140] + 3)
                for t in THRESHOLDS}
    return result


def compare(reference, measured):
    """Signed differences of shared numeric marks, never interpolated omissions."""
    result = {}
    for axis in AXES:
        before, after = reference[axis], measured[axis]
        if not all(d and d["scale"] for d in (before, after)):
            result[axis] = None
            continue
        old, new = ({m["label"]: m["angle_deg"] for m in d["scale"]["ticks"]} for d in (before, after))
        delta = {v: new[v] - old[v] for v in new if v in old}
        worst = max(delta, key=lambda v: abs(delta[v]))
        targets = []
        for level in REFERENCE_LEVELS[axis]:
            # Do not extrapolate or silently bridge an occluded graduation.
            anchors = neighbours(axis, level)
            if not all(v in delta for v in anchors):
                continue
            a, b = (float(np.interp(level, anchors, [d[v] for v in anchors])) for d in (old, new))
            targets.append(dict(level=level, anchors=anchors, classic_deg=a, view_deg=b, delta_deg=b-a,
                                uses_outlier=any(v in after["scale"]["outside_classic_tolerance"] for v in anchors)))
        result[axis] = dict(shared=len(delta), tick_delta_deg=delta, worst_label=worst,
                            max_abs_deg=abs(delta[worst]), median_abs_deg=median(map(abs, delta.values())),
                            over_limit=[v for v, diff in delta.items() if abs(diff) > TICK_LIMIT],
                            needle_delta_deg=after["needle"]["angle_deg"] - before["needle"]["angle_deg"],
                            interpolated_targets=targets,
                            radius_ratio=after["radius_px"] / before["radius_px"])
    return result


def neighbours(axis, level):
    labels = classic_scale.TICKS[axis]
    if level in labels:
        return [level]
    return [max(v for v in labels if v < level), min(v for v in labels if v > level)]


def negatives(frame, measured, reader):
    """Challenge the existing compact reader on copies of one accepted A1 raster."""
    rejected = {}
    if reader["kmh"]["direct"] == 0:
        copy = frame.copy()
        copy[477:534, 1530:1667, :3] = 0
        rejected["digital_zero_removed"] = dials.compact_read(copy) is None
    for axis in AXES:
        reading = measured[axis]
        cx, cy = reading["center_px"]
        rows, cols = np.mgrid[int(cy)-155:int(cy)+157, int(cx)-155:int(cx)+157]
        x, y = cols - cx, rows - cy
        r, angle = np.hypot(x, y), degrees(x, y)
        band = (.53 * reading["radius_px"] <= r) & (r < .86 * reading["radius_px"])
        blue, green, red = frame[rows, cols, :3].astype(np.int16).transpose(2, 0, 1)
        ink = band & (red > 105) & (red - np.maximum(blue, green) > 65)
        copy = frame.copy()
        copy[rows[ink], cols[ink], :3] = 0
        rejected[axis + "_shaft_removed"] = dials.compact_read(copy) is None
        other = 270 if abs(reading["needle"]["angle_deg"] - 270) > 30 else 180
        fork = band & (abs(angle - other) < 1.5)
        copy = frame.copy()
        copy[rows[fork], cols[fork], :3] = [0, 0, 255]
        rejected[axis + "_second_shaft"] = dials.compact_read(copy) is None

        # Move a measured tick without changing its area, hue or radial order.
        ticks = reading["scale"]["ticks"]
        target = next((t for t in ticks if t["label"] == 130), ticks[len(ticks)//2])
        theta = target["angle_deg"]
        tick = (r >= 131) & (r < 145) & (abs(angle - theta) < 1.4) & (red >= dials.TICK_RED)
        iy, ix = rows[tick], cols[tick]
        copy = frame.copy()
        copy[iy, ix, :3] = 0
        rejected[axis + "_tick_removed"] = dials.compact_read(copy) is None
        dy, dx = np.rint(3 * np.array([np.cos(np.radians(theta)), -np.sin(np.radians(theta))])).astype(int)
        copy[iy + dy, ix + dx, :3] = frame[iy, ix, :3]
        rejected[axis + "_tick_shifted"] = dials.compact_read(copy) is None
    return rejected


def pixels(row):
    raw = row["source"].read()
    if sha256(raw).hexdigest() != row["sha256"] or crc32(raw) != row["crc32"]:
        raise ValueError(f"Changed A1 archive: {row['file']}")
    return raw


def measure(raw, view):
    frame = np.frombuffer(raw, np.uint8).reshape(720, 1920, 4)
    return {axis: dial(frame, view, axis) for axis in AXES}


def confirmation(rows):
    """Only consecutive, distinct verified latches count, even with repeated bytes."""
    first = previous = None
    for row in rows:
        if (previous is None or row["latch"] != previous["latch"] + 1
                or not 0 < row["us"] - previous["us"] <= proof.MAX_AGE_US):
            first = row
        previous = row
        n = row["latch"] - first["latch"] + 1
        duration = row["us"] - first["us"]
        if n >= proof.MIN_TERMINAL_LATCHES and duration >= proof.MIN_TERMINAL_US:
            return dict(first_latch=first["latch"], confirmed_latch=row["latch"], latches=n,
                        first_us=first["us"], confirmed_us=row["us"], duration_us=duration,
                        published_us=row["published_us"])
    return None


# This is an independent audit contract, not the operator's pacing/drive plan.
COMPACT_STEPS = ((72, 0), (72, 2200), (118, 2200), (118, 3300), (120, 3300),
                 (130, 3300), (140, 3300), (118, 3300), (0, 0))


def compact_plan(trial, run, commands, origin):
    zero = dict(speed_kmh=0, tach_rpm=0)
    view = dict(zero, key="view")
    steps = [dict(speed_kmh=k, tach_rpm=r) for k, r in COMPACT_STEPS]
    plan = [zero, view, zero, *steps, view, zero]
    records = trial.get("records", [])
    return (trial.get("scenario") == "compact" and trial.get("run") == run
            and trial.get("clock") == "CLOCK_MONOTONIC" and trial.get("source") == "SIMULATED"
            and trial.get("status") == "delivered" and trial.get("plan") == plan
            and len(records) == len(commands) == len(plan)
            and all(record.get("target") == target and record.get("seq") == cmd["seq"] == index
                    and record.get("instance") == cmd["instance"] == commands[0]["instance"]
                    and all(cmd[k] == target.get(k) for k in (*zero, "key"))
                    and cmd["ack_us"] is not None and type(record.get("issue_us")) is int
                    and type(record.get("ack_seen_us")) is int
                    and record["issue_us"] <= origin + cmd["issued_us"]
                    <= origin + cmd["ack_us"] <= record["ack_seen_us"]
                    for index, (cmd, record, target) in enumerate(zip(commands, records, plan), 1)))


def optical(row, files, observations):
    """Read both shafts and visible ticks before inspecting a command or reference."""
    item = files[row["sha256"]]
    view, reader = item["view"], item["compact_reader"]
    fit = observations.get(item.get("measurement_file"))
    angles = {}
    if view == "classic":
        angles = {k: v["angle"] for k, v in row["needles"].items() if v}
    elif fit:
        angles = {k: fit[k]["needle"]["angle_deg"] for k in AXES if fit[k] and fit[k]["needle"]}
    # A failed second fit leaves an angle observation, never a calibrated pair.
    valid = len(angles) == 2 and (view == "classic" or (
        view == "compact" and reader is not None and all(
            fit[k]["scale"] and abs(reader[k]["angle"] - angles[k]) <= TICK_LIMIT
            and fit[k]["scale"]["excluded_near_needle"] == reader[k]["ticks"]["excluded_near_needle"]
            for k in AXES)))
    return dict(row, view=view, angles=angles, valid=valid, fit=fit, crops=item.get("dial_sha256"),
                digital_kmh=reader["kmh"]["direct"] if reader else None)


def spans(samples):
    """Keep gaps, view changes and motion. Ignore changes outside the two compact dials."""
    groups = []
    for row in samples:
        if groups:
            last = groups[-1][-1]
            if (row["latch"] == last["latch"] + 1 and 0 < row["us"] - last["us"] <= proof.MAX_AGE_US
                    and all(row[k] == last[k] for k in ("view", "valid", "angles", "crops"))):
                groups[-1].append(row)
                continue
        groups.append([row])
    return groups


def point(row):
    return dict(latch=row["latch"], us=row["us"], published_us=row["published_us"],
                file=row["file"], sha256=row["sha256"], crc32=row["crc32"], view=row["view"],
                angles_deg=row["angles"],
                paired_read=row["valid"], digital_kmh=row["digital_kmh"],
                speed_mask_sha256=row.get("speed_mask_sha256"))


def anchors_for(row, axis, level, history):
    """Use one measured scale. Never bridge a missing mark or select by lowest residual."""
    if not row["valid"] or row["view"] != "compact" or not 0 <= level <= classic_scale.TICKS[axis][-1]:
        return None
    labels = neighbours(axis, level)
    dial = row["fit"][axis]
    current = {t["label"]: t["angle_deg"] for t in dial["scale"]["ticks"]}
    for source in (row, *reversed(history)):
        if source is not row and (not source["valid"] or source["view"] != "compact"
                                  or source["published_us"] >= row["us"]):
            return None
        reference = source["fit"][axis]
        observed = {t["label"]: t["angle_deg"] for t in reference["scale"]["ticks"]}
        if not all(v in observed for v in labels):
            continue
        if source is not row:
            # Only a covered graduation may use a preceding stable position.
            # Check every shared tick, the radius and the center on this same view.
            overlap = current.keys() & observed.keys()
            if (any(v not in current and v not in dial["scale"]["excluded_near_needle"] for v in labels)
                    or len(overlap) < len(classic_scale.TICKS[axis]) - 2
                    or max(abs(current[k] - observed[k]) for k in overlap) > TICK_LIMIT
                    or abs(reference["radius_px"] - dial["radius_px"]) > .25
                    or max(abs(x-y) for x, y in zip(reference["center_px"], dial["center_px"])) > .25):
                return None
        degrees_at_marks = [observed[v] for v in labels]
        target = float(np.interp(level, labels, degrees_at_marks))
        error = row["angles"][axis] - target
        return dict(source="same_raster" if source is row else "previous_compact_position",
                    file=source["file"], latch=source["latch"], published_us=source["published_us"],
                    previous_terminal_seq=source.get("reference_seq"),
                    labels=labels, angles_deg=degrees_at_marks, interpolated=len(labels) > 1,
                    outside_classic_tolerance=[v for v in labels
                                               if v in reference["scale"]["outside_classic_tolerance"]],
                    target_deg=target, observed_deg=row["angles"][axis], residual_deg=error,
                    within_angular_tolerance=abs(error) <= proof.TOLERANCE_DEG)
    return None


def hmi_evidence(events, totals, command, stop):
    """Report untagged HMI candidates, never treating an SPI ACK as a display update."""
    start = command["first_kss_us"]

    def hit(name, since, **values):
        total, rows = totals.get(name, {}), events[name]
        if (since is None or total.get("translations", 0) <= 0 or total.get("mismatches") != 0
                or total.get("count") != len(rows) or any(r["n"] != i for i, r in enumerate(rows, 1))):
            return None
        return next((r["us"] for r in rows if since <= r["us"] < stop
                     and all(r.get(k) == v for k, v in values.items())), None)

    if command["key"] == "view":
        press = command["press"]
        mfl = hit("key.mfl", press and press["us"], rdi=35, rsi=1)
        convert = hit("key.convert", mfl, rsi=561)
        return dict(mfl=mfl, convert=convert, view=hit("key.hmi", convert, rsi=561))
    # SW0088 observations on L089: speed in hundredths, selector 2 in RPM's high word.
    return dict(kmh=hit("speed.set", start, rsi=command["speed_kmh"] * 100),
                rpm=hit("rpm.store", start, access="wr", size=4, value=0x20000 + command["tach_rpm"]))


def stable_intervals(trace, command, history):
    """Report each post-ACK plateau independently of coverage at the closing boundary."""
    intervals = []
    levels = dict(kmh=command["speed_kmh"], rpm=command["tach_rpm"])
    for group in trace:
        first, last = group[0], group[-1]
        held = confirmation(group)
        if not held or not first["valid"]:
            continue
        marks = {axis: anchors_for(last, axis, level, history) if command["transport_verified"] else None
                 for axis, level in levels.items()}
        intervals.append(dict(first=point(first), last=point(last), latches=len(group),
                              duration_us=last["us"] - first["us"], confirmation=held, marks=marks))
    return intervals


def view_change(command, baseline, rows):
    """Observe both rim trajectories through the first independently stable opposite view."""
    if command["key"] != "view" or not baseline or command["speed_kmh"] or command["tach_rpm"]:
        return None
    target = {"classic": "compact", "compact": "classic"}[baseline["view"]]
    result = next((i for i in command["stable_intervals"] if i["first"]["view"] == target), None)
    if not result:
        return None
    end = result["confirmation"]["confirmed_latch"]
    path = [baseline] + [r for r in rows if r["latch"] <= end]
    continuous = (all(r["rims"] for r in path) and all(
        a["latch"] + 1 == b["latch"] and 0 < b["us"] - a["us"] <= proof.MAX_AGE_US
        for a, b in zip(path, path[1:])))
    hmi, ack = command["hmi_candidates_us"]["view"], command["ack_us"]
    direction = -1 if target == "compact" else 1
    sides = {}
    for index, name in enumerate(("left", "right")):
        changes = []
        for sample in path:
            width = sample["rims"][index][0] if sample["rims"] else None
            if not changes or changes[-1]["width_px"] != width:
                changes.append(dict(latch=sample["latch"], us=sample["us"], width_px=width,
                                    file=sample["file"], sha256=sample["sha256"]))
        monotone = continuous and len(changes) >= 2 and all(
            direction * (b["width_px"] - a["width_px"]) > 0 for a, b in zip(changes, changes[1:]))
        ordered = bool(monotone and command["transport_verified"] and hmi is not None
                       and changes[1]["us"] > max(hmi, ack))
        sides[name] = dict(changes=changes, monotone=monotone, after_hmi_and_ack=ordered)
    return dict(baseline=point(baseline), destination=result["first"], confirmation=result["confirmation"],
                direction="smaller" if direction < 0 else "larger", continuous=continuous, sides=sides,
                both_sides_after_hmi_and_ack=all(s["after_hmi_and_ack"] for s in sides.values()))


def keep_prior_geometry(cmd):
    # A crossing publication cannot establish a terminal state or a time anchor.
    # Preserve only earlier terminal calibrations if the current compact plateau
    # stops immediately before that single excluded latch.
    coverage = cmd["coverage"]
    crossing = coverage["crossing_boundary"]
    intervals = cmd["stable_intervals"]
    return bool(cmd["transport_verified"] and cmd["key"] is None and intervals
                and len(crossing) == 1 and crossing == coverage["unavailable_latches"]
                and intervals[-1]["last"]["view"] == "compact"
                and intervals[-1]["last"]["latch"] + 1 == crossing[0])


def command_window(samples, visible, command, stop, previous, history):
    start, ack = command["issued_us"], command["ack_us"]
    before = [r for r in samples if r["published_us"] < start and start - r["us"] <= proof.MAX_AGE_US]
    expected = [n for n, t in visible.items() if start <= t < stop]
    rows = [r for r in samples if start <= r["us"] and r["published_us"] < stop]
    available = {r["latch"] for r in rows}
    missing = [n for n in expected if n not in available]
    after = [r for r in rows if ack is not None and r["us"] > ack]
    trace = spans(after)
    crossing = [r["latch"] for r in samples if start <= r["us"] < stop <= r["published_us"]]
    command["coverage"] = dict(visible=len(expected), verified=len(rows), unavailable_latches=missing,
                               crossing_boundary=crossing,
                               crossing_issue=[r["latch"] for r in samples if r["us"] < start <= r["published_us"]],
                               after_ack=len(after), geometry=dict(Counter(r["view"] for r in after)),
                               compact_pairs=sum(r["view"] == "compact" and r["valid"] for r in after))
    command["trace"] = [dict(first_latch=g[0]["latch"], last_latch=g[-1]["latch"], file=g[0]["file"],
                             first_us=g[0]["us"], last_us=g[-1]["us"], digital_kmh=g[0]["digital_kmh"],
                             view=g[0]["view"], angles_deg=g[0]["angles"], paired_read=g[0]["valid"])
                        for g in trace]
    prior = spans(before)
    baseline = before[-1] if prior and before[-1]["valid"] and confirmation(prior[-1]) else None
    if baseline and any(baseline["us"] < t < start for t in visible.values()):
        baseline = None
    command["baseline"] = point(baseline) if baseline else None
    command["stable_intervals"] = stable_intervals(trace, command, history)
    command["view_change"] = view_change(command, baseline, rows)
    command["last_observed"] = point(after[-1]) if after else None
    command["terminal"] = command["transition"] = command["first_speed_mask_change"] = None
    if baseline and baseline.get("speed_mask_sha256"):
        changed_mask = next((r for r in after if r.get("speed_mask_sha256")
                             and r["speed_mask_sha256"] != baseline["speed_mask_sha256"]), None)
        if changed_mask:
            command["first_speed_mask_change"] = point(changed_mask)
    command["marks"] = {key: None for key in AXES}
    if not after or not after[-1]["valid"]:
        command["observation"] = "unreadable_pair" if after else "no_post_ack_latch"
        return None
    last = after[-1]
    held = confirmation(trace[-1])
    if not held or stop - last["us"] > proof.MAX_AGE_US or not expected or last["latch"] != expected[-1]:
        command["observation"] = "unstable_or_incomplete_end"
        return None
    command["terminal"] = dict(**held, last_latch=last["latch"], last_us=last["us"],
                               tail_latches=len(trace[-1]), tail_duration_us=last["us"] - held["first_us"],
                               last_to_boundary_us=stop - last["us"])
    levels = dict(kmh=command["speed_kmh"], rpm=command["tach_rpm"])
    command["observation"] = "stable_" + last["view"]
    if command["transport_verified"]:
        for axis, level in levels.items():
            command["marks"][axis] = anchors_for(last, axis, level, history)
    if baseline and previous:
        required = {k for k in AXES if levels[k] != previous[k]}
        view = command["key"] == "view"
        hmi = command["hmi_candidates_us"]
        changed = {k for k in AXES if abs(last["angles"][k] - baseline["angles"][k]) > 2 * proof.TOLERANCE_DEG}
        if view:
            effect = not required and {baseline["view"], last["view"]} == {"classic", "compact"}
            probes = [hmi["view"]]
        else:
            effect = (bool(required) and last["view"] == baseline["view"] == "compact"
                      and changed == required and all(
                          (last["angles"][k] - baseline["angles"][k]) * (levels[k] - previous[k]) > 0
                          for k in required) and all(abs(last["angles"][k] - baseline["angles"][k])
                                                     <= proof.TOLERANCE_DEG for k in set(AXES) - required))
            probes = [hmi[k] for k in required]
        first = next((g for g in trace if g[0]["view"] == last["view"] and g[0]["angles"] == last["angles"]
                      and g[0]["valid"] and confirmation(g)), None)
        if effect and first:
            # First sighting, not a later matching group after a hole, bounds continuity.
            seen = next(r for r in rows if r["view"] == last["view"] and r["angles"] == last["angles"])
            gap = any(n < first[0]["latch"] for n in missing)
            ordered = seen["valid"] and seen["us"] > ack and all(t is not None and t < seen["us"] for t in probes)
            command["transition"] = dict(kind="view" if view else "needles", axes=[] if view else sorted(changed),
                                         first_seen=point(seen), first_stable=confirmation(first),
                                         issued_to_latch_us=seen["us"] - start,
                                         issued_to_publication_us=seen["published_us"] - start,
                                         transport_and_hmi_before=bool(command["transport_verified"] and ordered),
                                         gap_before_stable=gap)
    return last


def dynamic(directory, origin, end, requests, rows, visible, files, observations):
    by_file = {m["file"]: m for m in observations.values()}
    samples = [optical(row, files, by_file) for row in rows]
    verified_origin, source, timeline = proof.recorded_events(directory)
    if origin != verified_origin or source != "lifecycle":
        raise ValueError("Unverified lifecycle identity")
    events = defaultdict(list)
    for event in timeline:
        events[event["name"]].append(event)
    totals = proof.load(directory / "totals.json")
    issues = []
    options = proof.load(directory / "run.json")["options"]
    if (str(options.get("synthetic")) != "False"
            or any(k not in options or str(options[k]) != v for k, v in wheel_geometry.wheel.INPUT.items())):
        issues.append("Unverified SW0088 vehicle input configuration")
    seqs = [r["seq"] for r in requests]
    if (seqs != sorted(set(seqs)) or len({r["instance"] for r in requests}) > 1
            or any(a["seq"] not in seqs for a in events["vehicle.spi_ack"])):
        issues.append("Ambiguous command identities")
    # Use only the original KSS parser and per-command transport contract,
    # independent of the changing operator and wheel scenario definitions.
    instruments, wheels = wheel_geometry.wheel.kss(directory / "qemu.log", origin, issues)
    traced = [{k: v for k, v in e.items() if k not in ("name", "n")} for e in events["kss.instruments"]]
    if (traced != [s for batch in instruments.values() for s in batch]
            or set(wheels) - set(seqs) or [c for c in instruments if c] != seqs):
        issues.append("KSS sequence differs from the request log or timeline")
    menus = proof.menu_times(directory, events, origin)
    if menus is None:
        issues.append("Unknown menu boundaries")
    commands, history, previous = [], [], None
    for i, request in enumerate(requests):
        seq, start = request["seq"], request["issued_us"]
        stop = requests[i + 1]["issued_us"] if i + 1 < len(requests) else end
        stop = min((t for t in menus or [] if start <= t < stop), default=stop)
        acks = [a for a in events["vehicle.spi_ack"] if a["seq"] == seq]
        cmd = wheel_geometry.wheel.transport(request, stop, acks, instruments[seq], wheels[seq])
        if issues:
            cmd["transport_verified"] = False
        cmd["window_end_us"] = stop
        cmd["hmi_candidates_us"] = hmi_evidence(events, totals, cmd, stop)
        if cmd["key"] is not None or any(
                start <= r["us"] < stop and r["view"] != "compact" for r in samples):
            history.clear()
        terminal = command_window(samples, visible, cmd, stop, previous, history)
        if terminal and terminal["view"] == "compact" and cmd["transport_verified"]:
            history.append(dict(terminal, reference_seq=seq))
        elif not keep_prior_geometry(cmd):
            history.clear()
        previous = dict(kmh=cmd["speed_kmh"], rpm=cmd["tach_rpm"])
        commands.append(cmd)
    path = directory / "scenario.json"
    trial = proof.load(path) if path.is_file() else {}
    plan = compact_plan(trial, directory.name, commands, origin)
    for i, cmd in enumerate(commands, 1):
        cmd["planned_view"] = ("compact" if 2 <= i <= 12 else "classic") if plan else None
        cmd["planned_view_observed"] = cmd["observation"] == "stable_" + cmd["planned_view"] if plan else None
    comparisons = {k: [c["marks"][k] for c in commands if c["marks"][k]] for k in AXES}
    return dict(scenario=trial.get("scenario"), compact_plan_matches=plan, issues=issues,
                commands=commands, transported=sum(c["transport_verified"] for c in commands),
                compact_terminals=sum(bool(c["terminal"] and c["last_observed"]["view"] == "compact")
                                      for c in commands),
                compared_axes={k: len(v) for k, v in comparisons.items()},
                max_abs_residual_deg={k: max((abs(a["residual_deg"]) for a in v), default=None)
                                      for k, v in comparisons.items()},
                scale_verified=False)


def analyze(directory):
    # recording checks the closed lifecycle, run identity, timeline and vehicle
    # log. latches binds A1 publications to DMA proofs and original BGRX files.
    origin, end, requests, events = wheel_geometry.recording(directory)
    rows, missing, coverage = wheel_geometry.latches(directory, events, origin, end)
    visible = {p["latch"]: p["us"] for p in events["gpu.present"] if p["different"] and 0 <= p["us"] < end}
    coverage.update(visible_latches=len(visible), missing_visible_latches=[n for n in visible if n in missing])
    files, observations, masks, accepted = {}, {}, {}, []
    counts = Counter()
    reference = controls = None
    for row in rows:
        view = geometry(row["rims"])
        counts[view] += 1
        digest = row["sha256"]
        if digest not in files:
            raw = pixels(row)
            reader = dials.compact_read(raw)
            item = dict(file=row["file"], sha256=digest, crc32=row["crc32"], view=view,
                        first_latch=row["latch"], latches=0, compact_reader=reader)
            files[digest] = item
            if view in ("compact", "transition"):
                frame = np.frombuffer(raw, np.uint8).reshape(720, 1920, 4)
                if view == "compact":
                    # The digital zero ROI from compact_read. A changed mask is not OCR.
                    ink = frame[477:534, 1530:1667, :3].min(axis=2) > 145
                    masks[digest] = sha256(ink.tobytes()).hexdigest()
                    crops = [sha256(frame[347:665, x:x+322].tobytes()).hexdigest() for x in (160, 1438)]
                    item["dial_sha256"] = dict(zip(AXES, crops))
                    key = tuple(crops)
                else:
                    key = (digest,)
                if key not in observations:
                    observation = dict(file=row["file"], view=view, **measure(raw, view))
                    observations[key] = observation
                    complete = all(observation[k] and observation[k]["scale"] for k in AXES)
                    if view == "compact" and reader and complete and controls is None:
                        controls = dict(file=row["file"], rejected=negatives(frame, observation, reader))
                item["measurement_file"] = observations[key]["file"]
        item = files[digest]
        row["speed_mask_sha256"] = masks.get(digest)
        item["last_latch"] = row["latch"]
        item["latches"] += 1
        if view == "classic" and not observations:
            reference = row
        if view == "compact" and item["compact_reader"]:
            accepted.append(row)

    classic = None
    if reference:
        raw = pixels(reference)
        strict = dials.scales(raw)
        classic = dict(source=wheel_geometry.witness(reference), reader=dials.read(raw),
                       verified=all(d["verified"] for d in strict.values()), **measure(raw, "classic"))
        if classic["verified"]:
            for record in observations.values():
                record["minus_classic"] = compare(classic, record)

    readings = [item["compact_reader"] for item in files.values()
                if item["view"] == "compact" and item["compact_reader"]]
    angles = {k: sorted({r[k]["angle"] for r in readings}) for k in AXES}
    context = [dict(seq=r["seq"], key=r.get("key"), issued_us=r["issued_us"],
                    kmh=r["speed_kmh"], rpm=r["tach_rpm"]) for r in requests]
    negative = [item for item in files.values() if item["view"] != "compact"]
    span = None
    if accepted:
        first, last = accepted[0], accepted[-1]
        between = [n for n in visible if first["latch"] <= n <= last["latch"]]
        span = dict(first_latch=first["latch"], last_latch=last["latch"], visible_latches=len(between),
                    duration_us=last["us"] - first["us"], missing_latches=[n for n in between if n in missing])
    try:
        changes = dynamic(directory, origin, end, requests, rows, visible, files, observations)
    except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
        # Keep B24's static evidence available even if a transport record is absent.
        changes = dict(error=str(error), scale_verified=False)
    return dict(run=directory.name, origin_us=origin, end_us=end, coverage=coverage, dynamic=changes,
                latches_by_geometry=dict(counts), requests=context, classic=classic,
                compact=dict(accepted_latches=len(accepted), distinct_angles_deg=angles,
                             distinct_dial_pairs=sum(o["view"] == "compact" for o in observations.values()),
                             first=wheel_geometry.witness(accepted[0]) if accepted else None,
                             first_to_last=span, first_confirmation=confirmation(accepted), scale_verified=False),
                negatives=dict(noncompact_files=len(negative),
                               unexpected_accepts=[item["file"] for item in negative if item["compact_reader"]],
                               in_memory=controls),
                measurements=list(observations.values()), rasters=list(files.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directories", type=Path, nargs="+")
    args = parser.parse_args()
    runs = []
    for directory in args.directories:
        try:
            runs.append(analyze(directory))
        except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
            runs.append(dict(run=directory.name, error=str(error)))
    report = dict(
        source="SW0088 HYBRID A1, 1920x720 BGRX. SHA-256 and CRC32 refer to decompressed pixels.",
        clock="Host CLOCK_MONOTONIC microseconds relative to lifecycle origin_us.",
        units="Clockwise degrees from +x, unwrapped through 360. Slope in degrees per rpm or km/h.",
        code_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
        module_sha256={Path(m.__file__).name: sha256(Path(m.__file__).read_bytes()).hexdigest()
                       for m in (classic_scale, dials, proof, wheel_geometry, wheel_geometry.wheel)},
        limits=dict(classic_tick_deg=TICK_LIMIT, compact_reader_association_deg=.42,
                    red_threshold=dials.TICK_RED, min_component_pixels=3, exclusion_deg=2,
                    min_latches=proof.MIN_TERMINAL_LATCHES, min_duration_us=proof.MIN_TERMINAL_US,
                    max_gap_us=proof.MAX_AGE_US, needle_tolerance_deg=proof.TOLERANCE_DEG),
        interpretation=[
            "Each view has a separate fit with a free speed hinge. Fits exclude OFF and the red 130.",
            "Compact speed labels assume Classic order and colours. Fit RMS alone cannot establish accuracy.",
            "The 130 offset uses the midpoint of the two neighbours. Indices start at zero.",
            "Only the compact digital zero is direct. Classic projections are never confirmations.",
            "Dynamic trace uses verified latches after ACK and before the next request, menu or end.",
            "Stable intervals do not establish terminal coverage. VIEW sides use only their own rim widths.",
            "A crossing latch is excluded. Earlier compact terminal marks can still calibrate the same geometry.",
            "A separate white tick within two degrees of the tip stays excluded from the fit.",
            "First sighting refers to angles. The digital mask at y477:534,x1530:1667 is min(BGR)>145.",
            "Compact marks describe angular residuals. Speed labels and HMI timing are hypotheses.",
            "Targets predict angles from visible marks. A flagged anchor exceeds the Classic tick tolerance.",
            "Confirmation concerns the view alone. First to last includes gaps and possible view changes."],
        m08=dict(status="PARTIAL", max_dynamic_needle_error_deg=None,
                 missing="Measure each shaft against independently interpolated compact marks at nonzero inputs. "
                         "Require KSS, SPI ACK, HMI update, consecutive A1 publications and digital speed. "
                         "Show independent changes at 72/118 km/h and 2200/3300 rpm, cross 120 km/h both ways "
                         "and return to stable zero in one run."),
        runs=runs)
    print(json.dumps(report, indent=2, allow_nan=False))
    return int(any("error" in run or "error" in run["dynamic"] for run in runs))


if __name__ == "__main__":
    raise SystemExit(main())
