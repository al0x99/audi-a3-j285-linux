"""Identify the SW0088 digital speed from closed A1 pixels, before inspecting inputs.

Use --catalog for a blind list of verified raster examples. For a held-out test
add --reference DIRECTORY LATCH FULL_BGRX_SHA256 KMH for each separately reviewed
image. Never use an operator request as a label. No nearest-template fallback.
Use --classic-pair to read two full-width Classic glyphs independently.
Use --classic-glyphs to segment Classic digits at black columns and identify
each complete glyph. A new string layout is flagged separately.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from zlib import crc32

import numpy as np

if __package__:
    from . import proof, wheel_geometry
else:
    import proof, wheel_geometry


# Coordinates are x0, y0, x1, y1 excluding the upper bounds. The two layouts
# have different digit sizes. Both must show the original km/h legend.
BOXES = {
    "classic": ((1420, 329, 1669, 410), (1509, 419, 1581, 452)),
    "compact": ((1530, 477, 1667, 534), (1566, 532, 1633, 559)),
}
RIMS = {"classic": wheel_geometry.CLASSIC, "compact": [(310, 321, 507), (310, 1599, 507)]}
UNITS = {
    "classic": "0a7f29d2d24b04f656bf357b5b3d5dcd56dda39f36bb6201e46523c9393fccc9",
    "compact": "ebbd8ea3a805a942e5d902ed6d3e953a8bd4aa483b5af693c4ee61d029a95155",
}
# Visual annotations of complete speed strings. Pin the source frame, not
# just the numerals. Source runs are controls, never independent tests.
REVIEWED = (
    ("L089", 7, "56cd6519d4f2912bbccf3ee5abe971900f1a6b72778c5b1398fc58012f0038cf",
     "classic", "20052ac5c2cb2d2778fd5c4cdd9e76146c2f27c61bdcad3706d900f975255951", 0),
    ("L089", 209, "20b109e600e2903a43e78829b53fb114a78d577e3c78405ceda7f0bec1556cec",
     "classic", "89d4bbfdda2bcd92bef771457830ba55af135d190af1209508000f16b8ab8c46", 100),
    ("L093", 328, "de2e485a84a7ce07a32c27e129e081ffe019e3114189596f16a89a611365fd1d",
     "compact", "8ed0a0115dbf4a1fac72f5762a2f79a83bbcbcadaee7d422ec39f3ed333b759e", 0),
)

# Coordinates are relative to the Classic speed box. The two slots have
# centers 90.5 and 158.5 in the 69 sample. All three source glyphs are
# 65 pixels wide, even where an adjacent 1 changes the string's spacing.
PAIR_X = (58, 126)
WIDTH = 65
LAYOUT = dict(run="L086", latch=654, kmh=69,
              sha256="c9a60758dbd1ce9b56915a3b58ef79c1194202243dd2581f1e1a94fcf7525bc8")
GLYPHS = (
    dict(run="L085", latch=542, kmh=140, digit=4, x=77,
         sha256="71466a6365a08ea3fc0648541acb20489b6155a54b7cb5e1bfeca4a939bd7526",
         glyph_sha256="c8ea932bc909eee5499ab753a1169be399fad6f9584f13b7a74c3dea6cc2bcde"),
    dict(run="L085", latch=632, kmh=160, digit=6, x=77,
         sha256="3a3e2e788c42db6c5cc0ff59d92530f42cd9cc81164fc1a00e0710d1812c942c",
         glyph_sha256="190a4645f9cc787c008515bb553758b8119f08a68aeb2d62ed5489c3c135a109"),
    dict(run="L085", latch=259, kmh=118, digit=8, x=148,
         sha256="607575f992682aeaaedd1899990503422d5963f0a2077e6a8cac3ee0c4582f2c",
         glyph_sha256="cfa29be5a4b77662f47b2b890b06b77dc5131545905508c04a13a80c64df3e25"),
)
GLYPH_VALUES = {g["glyph_sha256"]: g["digit"] for g in GLYPHS}

# Visually annotated independently of the limits trial. The left bearing
# of 2 or 3 is one pixel inside the regular cell, measured on 23 and 120.
TEXT_SOURCES = (
    dict(run="L085", latch=169, kmh=100,
         sha256="5ca154b41ec891c25f9d141e8a86c83032a792ad2bcb9ce1455b0426b6d8ea1d"),
    dict(run="L086", latch=444, kmh=23,
         sha256="a22bb01d66d6c1195f18897cd0b3d22cd0137de11a65df8d1934da0739c60c28"),
    dict(run="L085", latch=360, kmh=120,
         sha256="048d68f66cef7372a7a12f9221a65e4c55d01115a2b56d93a1fc5a5f26b5c321"),
)
SEGMENT_VALUES = {
    **GLYPH_VALUES,
    "96ec6cf077047dac29dfb48456c3d16df1e276dc514d5ea0a9266d3e3440af61": 0,
    "021488422190142f76d144f8bd9b25453b71887f4fc567348e80fe07ffa95d58": 1,
    "0583ad44cd9a4d1a8b873748bdbf1d767a13f450653bb55ebcc687897f66ce81": 2,
    "d852c35536a5612989761a953abf3c98fbf7aa8d7a267a5d0369c5e5e7730fd5": 3,
}


def _segments(digits):
    """Split only on completely black BGR columns. Never resize or align a glyph."""
    occupied = digits.any(axis=(0, 2))
    bounds = np.flatnonzero(np.diff(np.r_[False, occupied, False]))
    if len(bounds) not in (2, 4, 6):
        return []
    parts = []
    for left, right in bounds.reshape(-1, 2):
        digest = sha256(digits[:, left:right].tobytes()).hexdigest()
        parts.append(dict(left=int(left), right=int(right), bgr_sha256=digest, digit=SEGMENT_VALUES.get(digest)))
    return parts


def _layout(parts):
    """Classify measured spacing separately from the independently read digits."""
    digits = [p["digit"] for p in parts]
    if not digits or None in digits or (len(digits) > 1 and not digits[0]):
        return None
    starts = [p["left"] - int(p["digit"] in (2, 3)) for p in parts]
    if len(digits) == 1:
        return "zero" if digits == [0] and starts == [93] else None
    if len(digits) == 2:
        return "regular_pair" if 1 not in digits and tuple(starts) == PAIR_X else None
    if digits[0] == 1 and digits[-1] != 1:
        expected = [38, 93, 148] if digits[1] == 1 else [38, 77, 148]
        return "narrow_leading" if starts == expected else None
    if digits[0] != 2 or 1 in digits or 10 * digits[1] + digits[2] > 80:
        return None
    # No three-regular-glyph string was available for calibration. Require
    # a centered, uniform measured pitch within the observed regular range.
    # These are plausibility checks only. Never infer any digit from a slot.
    left, middle, right = starts
    if middle in (92, 93) and 68 <= middle - left == right - middle <= 71:
        return "regular_triple_unconfirmed"
    return None


def _glyph(digits, x):
    return sha256(digits[:, x:x+WIDTH].tobytes()).hexdigest()


def _pair(digits):
    left, right = PAIR_X
    if digits[:, :left].any() or digits[:, left+WIDTH:right].any() or digits[:, right+WIDTH:].any():
        return None
    return [_glyph(digits, x) for x in PAIR_X]


def signature(raw, rims, *, classic_pair=False, classic_glyphs=False):
    """Fingerprint every BGR pixel, including spacing, background and antialiasing."""
    view = next((name for name, pair in RIMS.items() if rims == pair), None)
    if view is None:
        return dict(view=None, reason="unsupported_rims")
    image = np.frombuffer(raw, np.uint8).reshape(720, 1920, 4)
    digits, unit = (image[y:b, x:r, :3] for x, y, r, b in BOXES[view])
    unit_sha = sha256(unit.tobytes()).hexdigest()
    ink = digits.min(axis=2) > 145
    reason = "unknown_unit" if unit_sha != UNITS[view] else ("blank" if not ink.any() else None)
    result = dict(view=view, reason=reason, unit_sha256=unit_sha, bgr_sha256=sha256(digits.tobytes()).hexdigest(),
                  mask_sha256=sha256(ink.tobytes()).hexdigest(), ink_pixels=int(ink.sum()))
    if classic_pair and view == "classic" and not reason:
        result["pair_sha256"] = _pair(digits)
    if classic_glyphs and not reason:
        if view != "classic":
            result["reason"] = "unsupported_rims"
        else:
            parts = _segments(digits)
            result.update(segments=parts, layout=_layout(parts))
            if parts and result["layout"] is None and all(p["digit"] is not None for p in parts):
                result["reason"] = "unverified_layout"
    return result


def scan(directory, *, classic_pair=False, classic_glyphs=False):
    meta = proof.load(directory / "run.json")
    if meta.get("category") == "SYNTHETIC" or str(meta.get("options", {}).get("synthetic")) != "False":
        raise ValueError("Recording is not identified as a firmware session")
    origin, end, requests, events = wheel_geometry.recording(directory)
    rows, missing, coverage = wheel_geometry.latches(directory, events, origin, end)
    fingerprints = {}
    for row in rows:
        digest = row["sha256"]
        if digest not in fingerprints:
            raw = row["source"].read()
            if sha256(raw).hexdigest() != digest or crc32(raw) != row["crc32"]:
                raise ValueError(f"Unverified A1 pixels at latch {row['latch']}")
            fingerprints[digest] = signature(raw, row["rims"], classic_pair=classic_pair, classic_glyphs=classic_glyphs)
        row["image"] = fingerprints[digest]
    visible = {p["latch"]: p["us"] for p in events["gpu.present"] if p["different"] and 0 <= p["us"] < end}
    coverage.update(visible_latches=len(visible), missing_visible_latches=[n for n in visible if n in missing])
    return origin, end, requests, rows, visible, coverage


def catalog(rows):
    unique = {}
    for r in rows:
        image = r["image"]
        key = image["view"], image.get("unit_sha256"), image.get("bgr_sha256")
        if key not in unique:
            unique[key] = dict(wheel_geometry.witness(r), **image, latches=0)
        unique[key]["latches"] += 1
    return list(unique.values())


def references(extras, tests):
    """External annotations must name a verified latch in a separate run."""
    training = list(REVIEWED)
    by_run = defaultdict(list)
    for path, number, digest, text in extras:
        run = Path(path)
        if run.name in tests or not text.isascii() or not text.isdigit() or not 0 <= int(text) <= 300:
            raise ValueError("Reference must be a different run and an annotated speed in 0..300")
        by_run[run].append((int(number), digest, int(text)))
    for run, additions in by_run.items():
        rows = {r["latch"]: r for r in scan(run)[3]}
        for latch, digest, speed in additions:
            row = rows.get(latch)
            if not row or row["sha256"] != digest or row["image"]["reason"]:
                raise ValueError(f"Unverified reference {run.name} latch {latch}")
            training.append((run.name, latch, digest, row["image"]["view"], row["image"]["bgr_sha256"], speed))
    labels, sources = {}, []
    for run, latch, digest, view, pixels, speed in training:
        if labels.setdefault((view, pixels), speed) != speed:
            raise ValueError("Conflicting visual annotations for identical digits")
        sources.append(dict(run=run, latch=latch, sha256=digest, view=view, bgr_sha256=pixels, kmh=speed))
    return labels, sources


def identify(image, labels):
    if image["reason"]:
        return None, image["reason"]
    value = labels.get((image["view"], image["bgr_sha256"]))
    if value is None and image["view"] == "classic" and image.get("layout"):
        value = int("".join(str(p["digit"]) for p in image["segments"]))
    if value is None and image["view"] == "classic" and image.get("pair_sha256"):
        tens, ones = (GLYPH_VALUES.get(s) for s in image["pair_sha256"])
        if tens is not None and ones is not None:
            return 10 * tens + ones, None
    return value, None if value is not None else "unknown_digits"


def point(row):
    needle = row["needles"].get("kmh")
    result = dict(wheel_geometry.witness(row), view=row["image"]["view"], kmh=row["kmh"],
                  needle_deg=needle["angle"] if needle else None,
                  bgr_sha256=row["image"].get("bgr_sha256"), reason=row["reason"])
    if "layout" in row["image"]:
        result["layout"] = row["image"]["layout"]
    return result


def connected(a, b):
    return (a["latch"] + 1 == b["latch"] and 0 < b["us"] - a["us"] <= proof.MAX_AGE_US
            and a["image"]["view"] == b["image"]["view"])


def changes(rows):
    """Find optical edges without any input values, time windows or needle hints."""
    edges = []
    for i, row in enumerate(rows):
        if not i or row["kmh"] is None:
            continue
        previous = rows[i-1]
        if (previous["kmh"] is None or row["kmh"] == previous["kmh"]
                or previous["image"]["view"] != row["image"]["view"]):
            continue
        before = rows[i-2] if i >= 2 else None
        after = rows[i+1] if i+1 < len(rows) else None
        held = bool(before and connected(before, previous) and before["kmh"] == previous["kmh"])
        pair = bool(after and connected(row, after) and row["kmh"] == after["kmh"])
        edges.append(dict(previous=point(previous), first=point(row), second=point(after) if pair else None,
                          consecutive=connected(previous, row), stable_before=held,
                          verified=held and pair and connected(previous, row)))
    return edges


def needle_timing(rows, edge_us):
    """Compare the digital latch to the terminal shaft angle, without a speed model."""
    def angle(row):
        return (row["needles"].get("kmh") or {}).get("angle")

    if len(rows) < 3 or angle(rows[-1]) is None:
        return None
    target = angle(rows[-1])
    tail = []
    for r in reversed(rows):
        if (angle(r) is None or abs(angle(r) - target) > proof.TOLERANCE_DEG
                or tail and not connected(r, tail[-1])):
            break
        tail.append(r)
    if (len(tail) < proof.MIN_TERMINAL_LATCHES or tail[0]["us"] - tail[-1]["us"] < proof.MIN_TERMINAL_US):
        return None
    return dict(angle_deg=target, latches=len(tail), first=point(tail[-1]), last=point(tail[0]),
                digital_to_terminal_us=tail[-1]["us"] - edge_us)


def timing(command, rows, visible, edges, stop, events):
    """Bind the sole observed change in the window. Never search for the requested value."""
    start, ack = command["issued_us"], command["ack_us"]
    window = [r for r in rows if start <= r["us"] and r["published_us"] < stop]
    available = {r["latch"] for r in window}
    missing = [n for n, t in visible.items() if start <= t < stop and n not in available]
    candidates = [e for e in edges if start <= e["first"]["us"] < stop]
    command.update(window_end_us=stop, changes=len(candidates), verified_latches=len(window),
                   unavailable_latches=missing, unreadable_latches=[r["latch"] for r in window if r["kmh"] is None],
                   digit_values=sorted({r["kmh"] for r in window if r["kmh"] is not None}),
                   timing=None, status="no_verified_change" if not candidates else "ambiguous_change")
    if len(candidates) != 1:
        if not candidates and (missing or not window or command["unreadable_latches"]):
            command["status"] = "incomplete_coverage"
        return
    edge, = candidates
    first = edge["first"]
    previous = [r for r in rows if r["published_us"] < start and start - r["us"] <= proof.MAX_AGE_US]
    # A latch just before issue can be published after it. It cannot count as
    # a response or a pre-issue publication, but must preserve the old digits.
    chain = [r for r in rows if len(previous) >= 2 and previous[-2]["latch"] <= r["latch"] <= first["latch"]]
    command["crossing_issue_latches"] = [r["latch"] for r in chain if r["us"] < start <= r["published_us"]]
    if (not edge["verified"] or edge["second"]["published_us"] >= stop or len(previous) < 2
            or not command["transport_verified"] or ack is None or first["us"] <= ack
            or not all(connected(a, b) for a, b in zip(chain, chain[1:]))
            or any(r["kmh"] != edge["previous"]["kmh"] for r in chain[:-1])):
        command["status"] = "incomplete_chain"
        return
    # The untagged HMI probes can precede the host's observation of the ACK.
    kss = command["first_kss_us"]
    writes = [r["us"] for r in events["speed.set"]
              if kss <= r["us"] < first["us"] and r.get("rsi") == first["kmh"] * 100]
    publish = [r["us"] for r in events["speed.publish"] if writes and writes[0] <= r["us"] < first["us"]]
    command["status"] = "observed_change" if first["kmh"] == command["speed_kmh"] else "different_digit"
    complete_tail = (not missing and stop - window[-1]["us"] <= proof.MAX_AGE_US
                     and all(r["kmh"] == first["kmh"] for r in window if r["us"] >= first["us"]))
    command["timing"] = dict(latch=first["latch"], from_kmh=edge["previous"]["kmh"], to_kmh=first["kmh"],
                             speed_set_candidates_us=writes, speed_publish_candidates_us=publish,
                             issue_to_latch_us=first["us"] - start, ack_to_latch_us=first["us"] - ack,
                             issue_to_publication_us=first["published_us"] - start,
                             latch_to_publication_us=first["published_us"] - first["us"],
                             needle_deg=first["needle_deg"],
                             terminal_needle=needle_timing(window, first["us"]) if complete_tail else None)
    if "layout" in first:
        command["timing"].update(from_layout=edge["previous"]["layout"], to_layout=first["layout"])


def correlate(directory, origin, end, requests, rows, visible, edges):
    verified, source, timeline = proof.recorded_events(directory)
    if verified != origin or source != "lifecycle":
        raise ValueError("Unverified lifecycle")
    events = defaultdict(list)
    for r in timeline:
        events[r["name"]].append(r)
    actual = [dict(r, issued_us=r["issued_us"] - origin) for r in events["vehicle.request"]]
    seqs = [r["seq"] for r in requests]
    problems = []
    samples, buttons = wheel_geometry.wheel.kss(directory / "qemu.log", origin, problems)
    wire = [{k: v for k, v in r.items() if k not in ("name", "n")} for r in events["kss.instruments"]]
    menus = proof.menu_times(directory, events, origin)
    if (actual != requests or seqs != sorted(set(seqs)) or len({r["instance"] for r in requests}) > 1
            or any(r["seq"] not in seqs for r in events["vehicle.spi_ack"])
            or [seq for seq in samples if seq] != seqs or set(buttons) - set(seqs)
            or wire != [s for group in samples.values() for s in group] or menus is None or problems):
        raise ValueError("Ambiguous input, menu or KSS timeline")
    result = []
    for i, request in enumerate(requests):
        seq = request["seq"]
        stop = requests[i + 1]["issued_us"] if i+1 < len(requests) else end
        stop = min((t for t in menus if request["issued_us"] <= t < stop), default=stop)
        acks = [a for a in events["vehicle.spi_ack"] if a["seq"] == seq]
        cmd = wheel_geometry.wheel.transport(request, stop, acks, samples[seq], buttons[seq])
        timing(cmd, rows, visible, edges, stop, events)
        result.append(cmd)
    return result


def _check_pair_reference(ref, row):
    if (row is None or row["sha256"] != ref["sha256"] or row["image"]["view"] != "classic"
            or row["image"]["reason"]):
        raise ValueError("Classic glyph reference has changed")
    raw = row["source"].read()
    if sha256(raw).hexdigest() != ref["sha256"]:
        raise ValueError("Classic reference pixels have changed")
    x, y, r, b = BOXES["classic"][0]
    digits = np.frombuffer(raw, np.uint8).reshape(720, 1920, 4)[y:b, x:r, :3]
    if ref in TEXT_SOURCES:
        parts = _segments(digits)
        if not _layout(parts) or [p["digit"] for p in parts] != [int(c) for c in str(ref["kmh"])]:
            raise ValueError("Wrong Classic glyphs or layout")
    elif "digit" in ref:
        if _glyph(digits, ref["x"]) != ref["glyph_sha256"]:
            raise ValueError("Wrong Classic glyph position")
    else:
        occupied = digits.any(axis=(0, 2))
        bounds = np.flatnonzero(np.diff(np.r_[False, occupied, False]))
        if (len(bounds) != 4 or list(bounds[::2] + bounds[1::2]) != [2*x + WIDTH for x in PAIR_X]
                or GLYPH_VALUES.get(_glyph(digits, PAIR_X[0])) != 6):
            raise ValueError("Wrong Classic slot centers")


def _classic_spans(rows, origin, labels, command=None):
    """Split on missing, stale or unknown pixels. Optionally require a whole post-ACK sample."""
    spans = []
    previous = None
    if command is not None:
        if not command["transport_verified"] or command["ack_us"] is None:
            return []
        rows = (r for r in rows if command["ack_us"] < r["us"] and r["published_us"] < command["window_end_us"])
    for row in rows:
        image = row["image"]
        if row["kmh"] is None or image["view"] != "classic":
            previous = None
            continue
        key = image["view"], image["bgr_sha256"]
        if (previous is None or not connected(previous, row)
                or previous["image"]["bgr_sha256"] != key[1]):
            method = "whole_text"
            if key not in labels:
                method = "exact_glyphs" if "segments" in image else "two_glyphs"
            spans.append(dict(kmh=row["kmh"], method=method,
                              bgr_sha256=key[1], first_latch=row["latch"], first_us=origin + row["us"],
                              first_published_us=origin + row["published_us"]))
            if "segments" in image:
                spans[-1].update(layout=image["layout"], segments=image["segments"])
        spans[-1].update(last_latch=row["latch"], last_us=origin + row["us"],
                         last_published_us=origin + row["published_us"])
        previous = row
    return spans


def analyze(directory, labels, sources, blind=False, *, classic_pair=False, classic_glyphs=False):
    if proof.load(directory / "run.json").get("category") == "SYNTHETIC":
        return dict(run=directory.name, excluded="synthetic", readings=0)
    origin, end, requests, rows, visible, coverage = scan(
        directory, classic_pair=classic_pair, classic_glyphs=classic_glyphs)
    examples = catalog(rows)
    report = dict(run=directory.name, origin_us=origin, end_us=end, coverage=coverage, catalog=examples)
    if blind:
        return report
    own = [s for s in sources if s["run"] == directory.name and (not classic_glyphs or s["view"] == "classic")]
    latches = {r["latch"]: r for r in rows}
    for ref in own:
        row = latches.get(ref["latch"])
        if (row is None or row["sha256"] != ref["sha256"] or row["image"]["view"] != ref["view"]
                or row["image"].get("bgr_sha256") != ref["bgr_sha256"] or row["image"]["reason"]):
            raise ValueError("Calibration example has changed")
    for row in rows:
        row["kmh"], row["reason"] = identify(row["image"], labels)
    for example in examples:
        example["kmh"], example["reason"] = identify(example, labels)
    pair_sources = (*GLYPHS, LAYOUT) if classic_pair or classic_glyphs else ()
    if classic_glyphs:
        pair_sources += TEXT_SOURCES
    if pair_sources:
        for ref in pair_sources:
            if ref["run"] == directory.name:
                _check_pair_reference(ref, latches.get(ref["latch"]))
                own.append(ref)
        report["classic_spans"] = _classic_spans(rows, origin, labels)
    edges = changes(rows)
    commands = correlate(directory, origin, end, requests, rows, visible, edges)
    if pair_sources:
        for cmd in commands:
            cmd["post_ack_classic_spans"] = _classic_spans(rows, origin, labels, cmd)
    reused = {ref["sha256"] for ref in (*sources, *pair_sources)}
    for edge in edges:
        edge["first_is_reference_raster"] = edge["first"]["sha256"] in reused
    report.update(calibration_only=bool(own), exact_reference_latches=sum(r["sha256"] in reused for r in rows),
                  readings=sum(r["kmh"] is not None for r in rows),
                  latches_by_value=dict(Counter(r["kmh"] for r in rows if r["kmh"] is not None)),
                  unknown=dict(Counter(r["reason"] for r in rows if r["reason"])),
                  changes=edges, commands=commands)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directories", type=Path, nargs="+")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--catalog", action="store_true", help="Unlabelled examples without the command log")
    mode.add_argument("--classic-pair", action="store_true",
                      help="Also read two Classic glyphs from {4,6,8} and list contiguous optical spans")
    mode.add_argument("--classic-glyphs", action="store_true",
                      help="Read complete Classic glyphs from {0,1,2,3,4,6,8} and report measured spacing")
    mode.add_argument("--reference", nargs=4, action="append", default=[],
                      metavar=("DIRECTORY", "LATCH", "SHA256", "KMH"))
    args = parser.parse_args()
    errors = (OSError, ValueError, TypeError, KeyError, IndexError)
    try:
        labels, sources = references(args.reference, {d.name for d in args.directories})
    except errors as error:
        parser.error(str(error))
    if args.classic_glyphs:
        sources = [s for s in sources if s["view"] == "classic"]
    runs = []
    for path in args.directories:
        try:
            runs.append(analyze(path, labels, sources, args.catalog, classic_pair=args.classic_pair,
                                classic_glyphs=args.classic_glyphs))
        except errors as error:
            runs.append(dict(run=path.name, error=str(error)))
    report = dict(source="SW0088 A1 HYBRID, BGRX 1920x720. Exact BGR signature of digits and unit.",
                  clock="Host CLOCK_MONOTONIC microseconds relative to lifecycle origin_us.",
                  code_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                  module_sha256={Path(m.__file__).name: sha256(Path(m.__file__).read_bytes()).hexdigest()
                                 for m in (proof, wheel_geometry, wheel_geometry.wheel)},
                  boxes_xyxy=BOXES, units_sha256=UNITS, runs=runs)
    if args.classic_pair:
        report["classic_pair"] = dict(
            layout=LAYOUT, glyphs=GLYPHS, slot_x=PAIR_X, width=WIDTH,
            scope="Two exact BGR glyphs and black margins at fixed Classic offsets. "
                  "A glyph reading does not imply a previously observed whole string. "
                  "Span timestamps are absolute host microseconds. Classic spans can cross requests. "
                  "Post-ACK spans require latch after verified SPI ACK and publication before the window ends.")
    if args.classic_glyphs:
        report["classic_glyphs"] = dict(
            references=(*GLYPHS, LAYOUT, *TEXT_SOURCES), digits_by_bgr_sha256=SEGMENT_VALUES,
            scope="Exact full-height BGR glyphs. Column bounds are relative to the Classic box, right excluded. "
                  "A regular_triple_unconfirmed reading identifies the glyphs only. "
                  "No full string or layout reference was available for that family. "
                  "Span timestamps are absolute host microseconds. Post-ACK spans require a latch after "
                  "verified SPI ACK and publication before the next request, menu or observation end.")
    if not args.catalog:
        report.update(references=sources, limits=[
            "Annotation runs are calibration only. Identical frames can recur in other recordings.",
            "A verified edge requires two consecutive latches on each side in the same geometry.",
            "Crossing latches check continuity only. The first changed latch must follow SPI ACK.",
            "HMI probes have no command ID. Terminal angle uses the final shaft position, not a value model.",
            "Publication is host evidence, not proof of browser paint or physical display time."])
    print(json.dumps(report, indent=2, allow_nan=False))
    return int(any("error" in r for r in runs))


if __name__ == "__main__":
    raise SystemExit(main())
