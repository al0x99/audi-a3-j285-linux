"""Read SW0088 Classic needles and scales from A1, independently of the vehicle request."""
from functools import cache
import json
from pathlib import Path
import sys

import numpy as np
from scipy.ndimage import binary_fill_holes, convolve1d, label


TICK_RED = 135
MIN_TICK_AREA = 20
SHADOW_HALF_WIDTH = .5
MAX_SHADOW_ERROR = 8


def needle(frame, cx, cy=370.5):
    left, top = int(cx + .5) - 264, int(cy + .5) - 264
    blue, green, red = frame[top:top+528, left:left+528, :3].astype(np.int16).transpose(2, 0, 1)
    weight = red - np.maximum(green, blue)
    y, x = np.nonzero((red > 90) & (weight > 45))
    dx, dy = x + left - cx, y + top - cy
    radius = np.hypot(dx, dy)
    theta = (np.degrees(np.arctan2(dy, dx)) - 90) % 360 + 90
    # Keep red radial marks with agreement across at least 9 of 12 rings.
    mask = (radius >= 144) & (radius < 264) & (theta >= 130) & (theta <= 410)
    angle, mass = theta[mask], weight[y, x][mask]
    band = ((radius[mask] - 144) / 10).astype(int)
    key = 900 * band + np.rint(2 * angle).astype(int)
    hist = np.bincount(key, minlength=12*900).reshape(12, 900)
    counts = convolve1d(hist, np.ones(9), axis=1, mode="constant")
    peaks = np.flatnonzero((counts >= 16).sum(axis=0) >= 9)
    if not len(peaks) or peaks[-1] - peaks[0] > 12:
        return None
    keep = abs(angle - (peaks[0] + peaks[-1]) / 4) <= 2.5
    band, angle, mass = band[keep], angle[keep], mass[keep]
    valid = np.bincount(band, minlength=12) >= 16
    if valid.sum() < 9:
        return None
    means = (np.bincount(band, angle * mass, minlength=12)[valid] /
             np.bincount(band, mass, minlength=12)[valid])
    agree = abs(means - np.median(means)) <= 0.35
    if agree.sum() < 9:
        return None
    return round(float(np.median(means[agree])), 3), int(agree.sum())


def read(data):
    frame = np.frombuffer(data, np.uint8).reshape(720, 1920, 4)
    result = {}
    for instrument, cx in [("rpm", 374.5), ("kmh", 1544.5)]:
        point = needle(frame, cx)
        if not point:
            result[instrument] = None
            continue
        angle, bands = point
        value = None
        if instrument == "rpm" and abs(angle - 138.61) <= .5:
            value = "OFF"
        elif 144.65 <= angle <= 395.35:
            t = min(395., max(145., angle))
            if instrument == "rpm":
                value = round(32 * (t - 145), 1)
            else:
                value = round(.8 * (t - 145) if t <= 295 else 120 + 1.6 * (t - 295), 1)
        result[instrument] = dict(angle=angle, bands=bands, reading=value)
    return result


@cache
def _annulus(inner, outer):
    # Pixel offsets from the integer part of each half-pixel center.
    offsets = np.arange(1 - outer, outer + 1)
    squared = (offsets - .5) ** 2
    r2 = squared[:, None] + squared
    i, j = np.nonzero((r2 > inner**2) & (r2 < outer**2))
    y, x = offsets[i], offsets[j]
    angle = (np.degrees(np.arctan2(y - .5, x - .5)) - 90) % 360 + 90
    arc = (angle >= 130) & (angle <= 410)
    return y[arc], x[arc], angle[arc], np.sqrt(r2[i, j][arc])


def _tick_sectors(a, marks):
    expected = np.array([t for _, t in marks])
    return np.searchsorted((expected[:-1] + expected[1:]) / 2, a)


def _tick_stats(a, d, red, green, marks):
    # Assign pixels to the nearest model mark, then measure each centroid.
    sector = _tick_sectors(a, marks)
    mass = np.bincount(sector, red - 80, minlength=len(marks))
    angles = np.bincount(sector, (red - 80) * a, minlength=len(marks)) / np.maximum(mass, 1)
    spread = np.zeros(len(marks))
    np.maximum.at(spread, sector, abs(a - angles[sector]))

    # Require ink at every radius from 270 through 280, folding endpoint
    # pixels into the outer bins. Two isolated ends do not make a tick.
    band = np.clip(d.astype(int), 270, 280) - 270
    profile = np.bincount(11*sector + band, minlength=11*len(marks)).reshape(-1, 11)
    area = profile.sum(axis=1)
    is_red = np.bincount(sector, green, minlength=len(marks)) < 100 * area
    visible = profile.all(axis=1) & (area >= MIN_TICK_AREA) & (area <= 80) & (spread < .65)
    return sector, profile, angles, is_red, visible


def _shadow_tick(frame, cx, marks, index, axis, references):
    value, target = marks[index]
    point = needle(frame, cx)
    if not point or abs(point[0] - axis) > .25 or abs(point[0] - target) <= 1.05:
        return None

    # Require two independently readable dials with the needle clear of the
    # mark on opposite sides. A repeated frame cannot corroborate itself.
    reference_angles = []
    for ref in references:
        if ref is None or not _scale(ref, cx, marks)["verified"]:
            return None
        other = needle(ref, cx)
        if not other:
            return None
        reference_angles.append(other[0])
    if min(reference_angles) > target - 3 or max(reference_angles) < target + 3:
        return None

    y, x, angle, radius = _annulus(266, 285)
    zone = abs(angle - target) < SHADOW_HALF_WIDTH
    outside = ~zone & (abs(angle - target) <= 1.05)
    if any((ref[y[outside] + 370, x[outside] + int(cx), 2] >= TICK_RED).any() for ref in references):
        return None
    a, d = angle[zone], radius[zone]
    rows, cols = y[zone] + 370, x[zone] + int(cx)
    before, after = (ref[rows, cols, :3] for ref in references)
    if not np.array_equal(before, after):
        return None

    # Fit a local transmission plane only on the two tick-free margins.
    # Weight by background brightness to limit quantization near black.
    observed = frame[rows, cols, :3].astype(float)
    light = before.sum(axis=1)
    inner, outer = (d < 269) & (light >= 60), (d > 282) & (light >= 60)
    if min(inner.sum(), outer.sum()) < 3:
        return None
    margin = inner | outer
    plane = np.c_[cols - cols.mean(), rows - rows.mean(), np.ones(len(d))]
    fit, _, rank, _ = np.linalg.lstsq(plane[margin] * light[margin, None],
                                     observed[margin].sum(axis=1), rcond=None)
    transmission = plane @ fit
    # Limit amplification to 4x and reject flat dimming. A shadow fades
    # across the needle and varies little along its shaft.
    t = np.deg2rad(axis)
    across = fit[1] * np.cos(t) - fit[0] * np.sin(t)
    along = fit[0] * np.cos(t) + fit[1] * np.sin(t)
    if (rank != 3 or transmission.min() < .25 or transmission.max() > 1 or np.ptp(transmission) < .25
            or across * (target - axis) <= 0 or abs(along) > .1 * abs(across)):
        return None

    # Only the current frame supplies ink. Check all channels and the exact
    # footprint against the unshaded mark. Allow at most 8 of 255 levels
    # of error per channel, including on subthreshold pixels.
    corrected = observed / transmission[:, None]
    lit = corrected[:, 2] >= TICK_RED
    reference = before[:, 2] >= TICK_RED
    residual = float(np.max(abs(corrected - before)))
    if residual > MAX_SHADOW_ERROR or not np.array_equal(lit, reference):
        return None
    _, _, angles, is_red, visible = _tick_stats(a[lit], d[lit], corrected[lit, 2],
                                                corrected[lit, 1], [marks[index]])
    evidence = dict(value=value, raw_pixels=int((observed[:, 2] >= TICK_RED).sum()),
                    corrected_pixels=int(lit.sum()), reference_pixels=int(reference.sum()),
                    reference_angles_deg=reference_angles, margin_pixels=int(margin.sum()),
                    max_bgr_error=round(residual, 3))
    return angles[0], is_red[0], visible[0], evidence


def _scale(frame, cx, marks, references=()):
    result = dict(verified=False, center=None, radius_px=None, ticks=[],
                  occluded=None, max_error_deg=None)
    if frame is None:
        return result

    # The green rim contributes about 290 pixels per 10 degrees on a complete dial.
    y, x, angle, radius = _annulus(296, 306)
    rim = frame[y + 370, x + int(cx), 1] > 115
    counts = np.histogram(angle[rim], bins=np.arange(135, 406, 10))[0]
    if np.any((counts < 200) | (counts > 350)):
        return result
    points = np.c_[2*x[rim] - 1, 2*y[rim] - 1, np.ones(rim.sum())]
    dx, dy, k = np.linalg.lstsq(points, radius[rim]**2, rcond=None)[0]
    r = np.sqrt(k + dx*dx + dy*dy)
    result["center"] = [round(float(cx + dx), 3), round(float(370.5 + dy), 3)]
    result["radius_px"] = round(float(r), 3)
    if max(abs(dx), abs(dy)) >= .25 or abs(r - 301) > .5:
        return result

    # The fitted center rounds to the nominal half pixel. Use R for the three
    # red speed marks as well as the white marks (docs/evidence/B2-scale.md).
    y, x, angle, radius = _annulus(266, 285)
    red = frame[y + 370, x + int(cx), 2]
    lit = red >= TICK_RED
    a, d = angle[lit], radius[lit]
    red = red[lit].astype(np.int16)
    green = frame[y[lit] + 370, x[lit] + int(cx), 1]

    # Only the needle crosses both margins of the tick band. A missing mark
    # can be excused only where this narrow red stroke actually overlaps it.
    edge = (d < 269) | (d > 282)
    axis = None
    if edge.any():
        axis = a[edge].mean()
        stroke = (abs(a - axis) < .65) & (red - green > 90)
        bands = np.unique(d[stroke].astype(int))
        if stroke.sum() < 60 or not stroke[edge].all() or len(bands) != 19:
            return result
        a, d, red, green = (v[~stroke] for v in (a, d, red, green))

    sector, profile, angles, is_red, visible = _tick_stats(a, d, red, green, marks)
    # Only retry a single underexposed mark with continuous raw ink, outside
    # the needle itself. Never excuse a missing band as a shadow.
    if references and axis is not None and np.count_nonzero(~visible) == 1:
        i, = np.flatnonzero(~visible)
        _, target = marks[i]
        if (1.05 < abs(axis - target) <= 2 and profile[i].all() and profile[i].sum() < MIN_TICK_AREA
                and np.all(abs(a[sector == i] - target) < SHADOW_HALF_WIDTH)):
            recovered = _shadow_tick(frame, cx, marks, i, axis, references)
            if recovered:
                angles[i], is_red[i], visible[i], result["shadow"] = recovered
    errors = []
    for i, (value, target) in enumerate(marks):
        # Half widths of the widest tick and the needle sum to about 1 degree.
        # A red stripe confined to the annulus cannot justify a missing tick.
        if axis is not None and abs(axis - target) <= 1.05:
            point = needle(frame, cx)
            if (point and abs(point[0] - axis) <= .25
                    and np.all(abs(a[sector == i] - target) < .75)):
                result["occluded"] = value
            continue
        if not visible[i] or is_red[i] != (value in (30, 50, 130)):
            continue
        theta = float(angles[i])
        errors.append(abs(theta - target))
        result["ticks"].append(dict(value=value, angle=round(theta, 3),
                                    error_deg=round(theta - target, 3)))
    if errors:
        result["max_error_deg"] = round(max(errors), 3)
        complete = len(errors) + (result["occluded"] is not None) == len(marks)
        # One tangential pixel at the tick radius subtends about 0.21 degrees.
        result["verified"] = complete and max(errors) <= .25
    return result


def _frame(data):
    pixels = np.frombuffer(data, np.uint8)
    return pixels.reshape(720, 1920, 4) if pixels.size == 720*1920*4 else None


def _models():
    rpm = [("OFF", 138.694)] + [(n, 145 + n / 32) for n in range(0, 8001, 250)]
    kmh = [(v, 145 + 1.25*v) for v in range(0, 121, 10)]
    kmh += [(v, 295 + .625*(v - 120)) for v in (130, *range(140, 281, 20))]
    return dict(rpm=(374.5, rpm), kmh=(1544.5, kmh))


def _scales(data, references=()):
    frame = _frame(data)
    return {name: _scale(frame, cx, marks, references) for name, (cx, marks) in _models().items()}


def scales(data) -> dict:
    """Verify Classic graduations on a 1920x720 BGRX frame.

    Tick angles and signed errors are in degrees. The only permitted omission
    is one tick under a confirmed needle, reported separately as occluded.
    """
    return _scales(data)


def scales_with_references(data, before, after) -> dict:
    """Verify scales with two nearby BGRX frames bracketing the observation.

    The caller checks session, timing and provenance of all three captures.
    A dial with a corrected tick reports its evidence separately in shadow.
    """
    if before is None or after is None:
        return scales(data)
    return _scales(data, (_frame(before), _frame(after)))


def _transmission(angle, radius, shaft, clear, observed):
    # Predict each pixel without seeing its radial band. The penumbra
    # curves across the shaft and varies slowly along it. Use a local
    # quadratic across and a linear term along (Gaussian widths in px).
    delta = np.deg2rad(angle - shaft)
    across, along = radius * abs(np.sin(delta)), radius * np.cos(delta)
    bands = radius.astype(int)
    light, dim = clear.sum(axis=1), observed.sum(axis=1)
    transmission = np.empty_like(radius)
    for i, band in enumerate(bands):
        u, v = (across - across[i]) / .3, (along - along[i]) / 4
        weight = np.exp(-.25 * (u*u + v*v))
        weight[(bands == band) | (light < 60)] = 0
        design = np.c_[np.ones(len(u)), u, u*u, v]
        fit, _, rank, singular = np.linalg.lstsq(design * (weight * light)[:, None],
                                                 weight * dim, rcond=None)
        if rank != 4 or singular[0] > 100 * singular[-1]:
            return None
        transmission[i] = fit[0]

    # Reject flat dimming, amplification above 4x and gradients inconsistent
    # with a shadow fading away from the needle.
    plane = np.c_[across, along, np.ones(len(across))]
    normal, radial, _ = np.linalg.lstsq(plane, transmission, rcond=None)[0]
    if (transmission.min() < .25 or transmission.max() > 1 or np.ptp(transmission) < .25
            or normal <= 0 or abs(radial) > .1 * normal):
        return None
    return transmission


def shadow_evidence(data, reference) -> dict | None:
    """Infer a single shaded Classic tick, or return None on any ambiguity.

    Supply two original 1920x720 BGRX captures. The caller verifies their
    provenance, session and timing. The returned angle is inferred from the
    corrected core. bands counts its pixels at radii 270 through 280, while
    raw_pixels counts the uncorrected pixels above threshold. This diagnostic
    never changes scales(), its measured ticks or its verification status.
    """
    if data is None or reference is None:
        return None
    current = scales(data)
    partial = [name for name, dial in current.items() if not dial["verified"]]
    if len(partial) != 1:
        return None
    name, = partial
    dial = current[name]
    cx, marks = _models()[name]
    if (dial["occluded"] is not None or len(dial["ticks"]) != len(marks) - 1
            or dial["max_error_deg"] > .25):
        return None
    seen = {tick["value"] for tick in dial["ticks"]}
    index = next(i for i, (v, _) in enumerate(marks) if v not in seen)
    value, target = marks[index]
    other = scales(reference)
    if not all(d["verified"] for d in other.values()) or other[name]["occluded"] == value:
        return None
    frame, ref = _frame(data), _frame(reference)
    point, free = needle(frame, cx), needle(ref, cx)
    if not point or not free or not 1.05 < abs(point[0] - target) <= 2:
        return None
    # Keep the entire reference patch at least 3 degrees from the shaft
    # even with the allowed .25 degree disagreement at its tip.
    if abs(free[0] - target) < 3 + .25 + SHADOW_HALF_WIDTH:
        return None

    y, x, angle, radius = _annulus(266, 285)
    observed, clear = (f[y + 370, x + int(cx), :3] for f in (frame, ref))
    fixed = (abs(angle - point[0]) > 4) & (abs(angle - free[0]) > 4)
    if not np.array_equal(observed[fixed], clear[fixed]):
        return None
    # Both shafts must reach the annulus. The direct reader already checks
    # the red stroke in all 19 rings when there is ink in either margin.
    margin = (radius < 269) | (radius > 282)
    zone = (abs(angle - target) < SHADOW_HALF_WIDTH) & (abs(angle - point[0]) > .75)
    outside = (_tick_sectors(angle, marks) == index) & ~zone
    for pixels, shaft in ((observed, point[0]), (clear, free[0])):
        red = pixels[:, 2].astype(np.int16)
        edge = margin & (red >= TICK_RED)
        if not edge.any() or abs(angle[edge].mean() - shaft) > .25:
            return None
        # Reject stray ink and any part of the clear tick that would
        # fall inside the current needle's antialiased edge.
        stroke = (abs(angle - angle[edge].mean()) < .65) & (red - pixels[:, 1] > 90)
        if (red[outside & ~stroke] >= TICK_RED).any():
            return None

    # Compare raw peaks to the unshaded background on the far side of the
    # mark, at the same eleven radii. Do not count the red needle fringe.
    side = (angle - target) * np.sign(target - point[0])
    guard = (side >= 2) & (side < 3) & (radius >= 270) & (radius < 281)
    background = np.zeros(11)
    np.maximum.at(background, radius[guard].astype(int) - 270, observed[guard, 2])
    a, d = angle[zone], radius[zone]
    raw, lit = observed[zone].astype(float), clear[zone].astype(float)
    transmission = _transmission(a, d, point[0], lit, raw)
    if transmission is None:
        return None
    corrected = raw / transmission[:, None]
    residual = float(np.max(abs(corrected - lit)))
    if residual > MAX_SHADOW_ERROR:
        return None

    # Count only the current frame's core, still above threshold after
    # subtracting the full error budget. Require two pixels in every band.
    core = corrected[:, 2] >= TICK_RED + MAX_SHADOW_ERROR
    interior = core & (d >= 270) & (d < 281)
    bands = d[interior].astype(int) - 270
    counts = np.bincount(bands, minlength=11)
    peaks = np.zeros(11)
    np.maximum.at(peaks, bands, raw[interior, 2])
    contrast = float(np.min(peaks - background))
    if not background.all() or counts.min() < 2 or contrast < 2 * MAX_SHADOW_ERROR:
        return None
    _, _, angles, is_red, visible = _tick_stats(a[core], d[core], corrected[core, 2],
                                                corrected[core, 1], [(value, target)])
    theta = float(angles[0])
    original = next(t for t in other[name]["ticks"] if t["value"] == value)
    if (not visible[0] or is_red[0] != (value in (30, 50, 130))
            or abs(theta - target) > .25 or abs(theta - original["angle"]) > .05):
        return None
    return dict(inferred=True, instrument=name, value=value, angle=round(theta, 3),
                error_deg=round(theta - target, 3), reference_angle_deg=original["angle"],
                needle_deg=point[0], reference_needle_deg=free[0],
                raw_pixels=int((raw[:, 2] >= TICK_RED).sum()), core_pixels=int(core.sum()),
                reference_pixels=int((lit[:, 2] >= TICK_RED).sum()), bands=counts.tolist(),
                min_contrast=int(contrast), max_bgr_error=round(residual, 3))


@cache
def _compact_grid():
    # Pixel centers relative to (320.5, 506.5) and (1598.5, 506.5).
    y, x = np.mgrid[-156:158, -156:158] - .5
    return x, y, np.hypot(x, y)


def _compact_rim(green, expected, axis=None):
    x, y, radius = _compact_grid()
    lit = (green > 115) & (abs(radius - expected) < 3)
    x, y = x[lit], y[lit]
    outer = expected == 153
    width, height = (310, 279) if outer else (174, 156)
    if not len(x) or abs(np.ptp(x) + 1 - width) > 2 or abs(np.ptp(y) + 1 - height) > 2:
        return None

    # Both arcs are open at the bottom. Only the inner one crosses the shaft.
    angles = 90 + (np.degrees(np.arctan2(y, x)) - 90) % 360
    if angles.min() < 125 or angles.max() > 415:
        return None
    bins = np.arange(128, 413)
    counts = np.histogram(angles, bins=bins)[0]
    if outer:
        if np.any((counts < 4) | (counts > 14)):
            return None
    elif np.any((counts == 0) & (abs(bins[:-1] + .5 - axis) > 4)) or counts.max() > 6:
        return None
    design = np.c_[2*x, 2*y, np.ones(len(x))]
    dx, dy, k = np.linalg.lstsq(design, radius[lit]**2, rcond=None)[0]
    r = np.sqrt(k + dx*dx + dy*dy)
    if max(abs(dx), abs(dy), abs(r - expected)) > .25:
        return None
    return dx, dy, r


def _compact_axis(red_ink, x, y, radius, angle, r):
    # Fit a directed line through the measured center. Test each band
    # independently so a second needle cannot masquerade as an average.
    edges = np.linspace(.53*r, .86*r, 9)
    shaft = red_ink & (radius >= edges[0]) & (radius < edges[-1])
    counts = np.histogram(radius[shaft], bins=edges)[0]
    if counts.min() < 3:
        return None
    points = np.stack((x[shaft], y[shaft]))
    vector = np.linalg.eigh(points @ points.T)[1][:, -1]
    vector *= np.sign(vector @ points.mean(axis=1))
    axis = 90 + (np.degrees(np.arctan2(vector[1], vector[0])) - 90) % 360
    deviations = angle[shaft] - axis
    sums = np.histogram(radius[shaft], bins=edges, weights=deviations)[0]
    # A fork near the tip can preserve the mean direction in each band.
    # In L093 the wider shaft narrows from ±3.1° to under ±1.7° at r > 120.
    if (np.max(abs(deviations)) > 3.5 or np.max(abs(deviations[radius[shaft] > 120])) > 1.8
            or np.max(abs(sums / counts)) > .35):
        return None

    # The tip must continue through all 14 radial bands of the tick annulus.
    tip = red_ink & (radius >= 131) & (radius < 145) & (abs(angle - axis) < 1.5)
    if len(np.unique(radius[tip].astype(int))) != 14 or abs(angle[tip].mean() - axis) > .25:
        return None
    return axis, int(counts.sum())


def _compact_ticks(red, green, radius, angle, axis, marks):
    # Use connected components as in A37. Isolated bright pixels can otherwise
    # bias a sector's centroid. The red 130 mark differs from the large model.
    lit = (red >= 135) & (radius >= 131) & (radius < 145) & (angle >= 130) & (angle <= 410)
    labels, _ = label(lit, np.ones((3, 3)))
    group = labels[lit]
    area = np.bincount(group)
    weight = red[lit] - 80
    centers = np.bincount(group, angle[lit] * weight) / np.maximum(1, np.bincount(group, weight))
    is_red = np.bincount(group, green[lit]) < 100 * area
    clear = np.flatnonzero((area >= 3) & (abs(centers - axis) > 2))
    clear = clear[np.argsort(centers[clear])]
    expected = [(v, t) for v, t in marks if abs(t - axis) > 2]
    if len(clear) != len(expected):
        return None

    errors, outliers = [], []
    distances = radius[lit]
    for i, (value, target) in zip(clear, expected):
        radii = distances[group == i]
        error = centers[i] - target
        # One tangential pixel here spans about .416 degrees. This is a
        # layout association limit, not the .25 degree scale criterion.
        if (not 10 <= area[i] <= 35 or len(np.unique(radii.astype(int))) < 9
                or is_red[i] != (value in (30, 50, 130)) or abs(error) > .42):
            return None
        errors.append(abs(error))
        if abs(error) > .25:
            outliers.append(dict(value=value, angle=round(float(centers[i]), 4),
                                 error_deg=round(float(error), 4)))
    excluded = [v for v, t in marks if abs(t - axis) <= 2]
    return dict(observed=len(expected), excluded_near_needle=excluded,
                max_error_deg=round(float(max(errors)), 4), outliers=outliers)


def _compact_dial(frame, cx, marks):
    blue, green, red = frame[350:664, cx-156:cx+158, :3].astype(np.int16).transpose(2, 0, 1)
    outer = _compact_rim(green, 153)
    if outer is None:
        return None
    dx, dy, r = outer
    x, y, _ = _compact_grid()
    x, y = x - dx, y - dy
    radius = np.hypot(x, y)
    angle = 90 + (np.degrees(np.arctan2(y, x)) - 90) % 360
    point = _compact_axis((red > 105) & (red - np.maximum(blue, green) > 65),
                          x, y, radius, angle, r)
    if point is None:
        return None
    axis, pixels = point
    inner = _compact_rim(green, 86, axis)
    if inner is None or max(abs(inner[0] - dx), abs(inner[1] - dy)) > .25:
        return None
    ticks = _compact_ticks(red, green, radius, angle, axis, marks)
    if ticks is None:
        return None
    # The numeric values are projections onto the large Classic scale.
    # No OFF or dynamic compact reading has been calibrated from L093.
    if not 144.65 <= axis <= 395.35:
        return None
    values, angles = zip(*[(v, t) for v, t in marks if v != "OFF"])
    projected = np.interp(axis, angles, values)
    return dict(center=[round(float(cx + .5 + dx), 3), round(float(506.5 + dy), 3)],
                inner_center=[round(float(cx + .5 + inner[0]), 3), round(float(506.5 + inner[1]), 3)],
                radius_px=round(float(r), 3), inner_radius_px=round(float(inner[2]), 3),
                angle=round(float(axis), 4), shaft_pixels=pixels, ticks=ticks,
                projected=round(float(projected), 2), direct=None)


def compact_read(bgrx) -> dict | None:
    """Measure a single SW0088 Classic compact A1 frame (docs/evidence/A37-compact.md).

    Require both final dial contours, shafts and landmark sets. Angles are
    measured clockwise from +x, unwrapped through 360 degrees. Only the
    central digital zero has a direct numeric reference. Other numbers are
    projections, never evidence of calibration or of a stable VIEW change.
    """
    try:
        frame = _frame(bgrx)
    except (TypeError, BufferError, ValueError):
        return None
    if frame is None:
        return None
    models = _models()
    rpm = _compact_dial(frame, 320, models["rpm"][1])
    if rpm is None:
        return None
    kmh = _compact_dial(frame, 1598, models["kmh"][1])
    if kmh is None:
        return None

    # L093's solitary zero has a 46x46 contour with one enclosed counter.
    ink = frame[477:534, 1530:1667, :3].min(axis=2) > 145
    glyph = ink[6:52, 46:92]
    counter = binary_fill_holes(glyph) & ~glyph
    zero = (ink.sum() == glyph.sum() == 886 and counter.sum() == 1078
            and label(glyph)[1] == label(counter)[1] == 1
            and np.all(glyph.sum(axis=0) >= 12) and np.all(glyph.sum(axis=1) >= 12))
    if zero != (abs(kmh["angle"] - 145) <= .35):
        return None
    if zero:
        kmh["direct"] = 0
    return dict(profile="classic_compact", projection="classic_large", scale_verified=False,
                rpm=rpm, kmh=kmh)


if __name__ == "__main__":
    if __package__:
        from .capture import decode
    else:
        from capture import decode
    for name in sys.argv[1:]:
        print(name, json.dumps(read(decode(Path(name)))))
