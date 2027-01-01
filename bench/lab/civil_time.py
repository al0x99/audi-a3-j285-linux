"""Audit SW0088 Classic clocks on archived A1 latches (M16), offline.

All *_us times except origin_us are host CLOCK_MONOTONIC offsets from origin_us.
resources.jsonl brackets civil minute edges independently of the guest clock.
Shape changes identify fields for visual review. Only the exact H4 reference
has known text. Neither a host time nor an APP event supplies a display reading.
"""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import pairwise
import json
from pathlib import Path
import re
import sys
from zlib import crc32
from zoneinfo import ZoneInfo

import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation

if __package__:
    from . import capture, proof
else:
    import capture
    import proof


ROME = ZoneInfo("Europe/Rome")
SW0088 = "8addeb04f4d9e613c29e55033336bcbf38fd2067d541064533ced1a868743f78"
CLOCKS = ("center", "bottom")
# H4, right and bottom exclusive. BGR digests from L065/live-003662.bgrx,
# also identical in L072/5636 and L079/1365. Exclude the X padding byte.
AREAS = {
    "title": ((730, 207, 1190, 261), "Datum & Uhrzeit",
              "2d3001227b64f421c944ecd62be8b22ff1a4b2745786f5de8e139ee0663992a7"),
    "center": ((753, 304, 1167, 375), "0:00",
               "1d8a75ecf1688aa74d77ef702645eb09a91af2430d2db64dac9a08d2e2280dbe"),
    "weekday": ((734, 379, 1186, 433), "Freitag",
                "119b9da255be756d21e5d4bc2e04582065d07c59843c27d81f7a6a2ad3685fe8"),
    "date": ((716, 435, 1204, 483), "0.0.0",
             "086f737b060613fb4cbaaf3f37d9054c85aca5368696b89e873955ce61dc274e"),
    "bottom": ((687, 635, 919, 694), "0:00",
               "db70384d2ac51356528f68cc34bda4e7236f8b9d2a62626d37fa45d23566a8ad"),
}


def spans(mask):
    edges = np.flatnonzero(np.diff(np.r_[False, mask, False])).tolist()
    return list(zip(edges[::2], edges[1::2]))


def clock_shape(mask, area):
    """Split H:MM or HH:MM at the two dots. Ignore spacing and horizontal shifts."""
    columns = spans(mask.any(axis=0))
    if len(columns) not in (4, 5):
        return None
    top, bottom, dots = (17, 61, (29, 53)) if area == "center" else (12, 40, (21, 36))
    height = bottom - top
    if abs(columns[0][0] + columns[-1][1] - mask.shape[1]) > height:
        return None
    digits = []
    for i, (left, right) in enumerate(columns):
        glyph = mask[:, left:right]
        rows = spans(glyph.any(axis=1))
        if i == len(columns) - 3:
            if (len(rows) != 2 or not height // 10 <= right - left <= height // 4
                    or any(abs(y - expected) > 3 or abs(y2 - y - (right - left)) > 2
                           for (y, y2), expected in zip(rows, dots))):
                return None
            continue
        if (len(rows) != 1 or abs(rows[0][0] - top) > 3 or abs(rows[0][1] - bottom) > 3
                or not height // 5 <= right - left <= height):
            return None
        ink = glyph[slice(*rows[0])]
        if not .1 < ink.mean() < .8:
            return None
        digits.append(ink.copy())
    return dict(hour=digits[:-2], minute_tens=digits[-2:-1], minute_units=digits[-1:])


def different_digits(left, right):
    """Require a shape difference beyond one-pixel edges and isolated specks."""
    if len(left) != len(right):
        return True
    for a, b in zip(left, right):
        if a is b or np.array_equal(a, b):
            continue
        x, y = np.zeros((2, *np.maximum(a.shape, b.shape)), dtype=bool)
        x[:a.shape[0], :a.shape[1]] = a
        y[:b.shape[0], :b.shape[1]] = b
        residual = (x & ~binary_dilation(y)) | (y & ~binary_dilation(x))
        if residual.sum() >= max(6, .05 * (x | y).sum()):
            return True
    return False


def field_changes(old, new):
    changes = {}
    for name in CLOCKS:
        a, b = old["clocks"][name], new["clocks"][name]
        if a and b:
            changes[name] = [key for key in a if different_digits(a[key], b[key])]
    return changes


def same_state(a, b):
    return (all(bool(a["clocks"][k]) == bool(b["clocks"][k]) for k in CLOCKS)
            and not any(field_changes(a, b).values()))


def inspect_pixels(bgr):
    regions, clocks = {}, {}
    for name, ((x, y, right, bottom), text, digest) in AREAS.items():
        crop = bgr[y:bottom, x:right, :3]
        data = crop.tobytes()
        mask = (crop >= 128).all(axis=2)
        regions[name] = dict(crc32=f"{crc32(data):08x}", bright=int(mask.sum()),
                             reference=text if sha256(data).hexdigest() == digest else None)
        if name in CLOCKS:
            clocks[name] = clock_shape(mask, name)
    return regions, clocks


def read_bgr(directory, record):
    path = directory / record["file"]
    if path.suffix == ".png":
        with Image.open(path, formats=["PNG"]) as image:
            rgb = np.asarray(image)
        if sha256(rgb.tobytes()).hexdigest() != record["rgb_sha256"]:
            raise ValueError(f"PNG changed during analysis: {path.name}")
        return rgb[:, :, ::-1]
    data = capture.decode(path)
    if sha256(data).hexdigest() != record["sha256"]:
        raise ValueError(f"A1 changed during analysis: {path.name}")
    return np.frombuffer(data, np.uint8).reshape(720, 1920, 4)[:, :, :3]


def images(directory, events, origin, end, issues):
    """Reuse the DMA, plane, SHA-256, CRC and PNG provenance checks of the A1 audit."""
    rejected = Counter()
    pubs = proof.publications(directory, events, origin, end, rejected)
    instance = events["vehicle.request"][0]["instance"] if events["vehicle.request"] else None
    saved = proof.rasters(directory, pubs, origin, instance, issues)
    measured = {key: inspect_pixels(read_bgr(directory, record)) for key, record in saved.items()}
    present = events["gpu.present"]
    times = [p["us"] for p in present]
    frames = [p["frame"] for p in present]
    selected = {}
    for pub in sorted(pubs.values(), key=lambda p: p["published_us"]):
        if bisect_right(times, pub["metadata_us"]) != bisect_right(frames, pub["publication_frame"]):
            rejected["latch_time_frame_disagree"] += 1
            continue
        record = saved.get(pub["sha256"])
        if not record or record["crc32"] != pub["crc32"]:
            rejected["unverified_pixels"] += 1
            continue
        number = pub["latch"]
        if number in selected:
            if selected[number]["sha256"] != pub["sha256"]:
                raise ValueError(f"Conflicting A1 publications for latch {number}")
            continue
        regions, clocks = measured[pub["sha256"]]
        png = [c["file"] for c in record["controls"]] + record.get("exports", [])
        selected[number] = dict(**pub, file=record["file"], png=png, rgb_sha256=record["rgb_sha256"],
                                regions=regions, clocks=clocks)
    missing = [p["latch"] for p in present if p["different"] and 0 <= p["us"] < end
               and p["latch"] not in selected]
    samples = [selected[p["latch"]] for p in present if p["latch"] in selected]
    coverage = dict(verified_latches=len(samples), missing_latches=missing,
                    rejected_publications=dict(rejected), distinct_images=len(measured))
    return samples, coverage


def host_edge(utc, lo, hi):
    # Subtract on the UTC timeline. The Rome hour can skip or repeat.
    before = (utc - timedelta(minutes=1)).astimezone(ROME)
    after = utc.astimezone(ROME)
    fields = []
    if before.hour != after.hour:
        fields.append("hour")
    if before.minute // 10 != after.minute // 10:
        fields.append("minute_tens")
    fields.append("minute_units")
    return dict(utc=utc.isoformat(), bracket_us=[lo, hi], from_rome=before.isoformat(),
                to_rome=after.isoformat(), expected_fields=fields)


def host_minutes(directory, origin, end, issues):
    """Use actual UTC/monotonic pairs. Never extrapolate run.json or a virtual clock."""
    path = directory / "resources.jsonl"
    if not path.is_file() or not (directory / "resources.json").is_file():
        issues.append("No paired host UTC and monotonic observations")
        return [], []
    pairs, kinds = [], []
    with path.open() as stream:
        for line in stream:
            row = json.loads(line)
            utc = datetime.fromisoformat(row["utc"])
            if utc.utcoffset() != timedelta(0) or type(row["host_us"]) is not int:
                raise ValueError("Invalid host UTC observation")
            pairs.append((row["host_us"] - origin, utc))
            kinds.append(row["event"])
    if len(pairs) < 2 or pairs[0][0] > 0 or pairs[-1][0] < end:
        issues.append("Host UTC samples do not cover the session")
        return [], []
    summary = proof.load(directory / "resources.json")
    if (kinds != ["start"] + ["sample"] * (len(pairs) - 2) + ["close"]
            or summary["samples"] != len(pairs)
            or any((summary[key + "_us"] - origin, datetime.fromisoformat(summary[key + "_utc"])) != pair
                   for key, pair in (("start", pairs[0]), ("end", pairs[-1])))):
        issues.append("Host UTC samples disagree with the closed resource log")
        return [], []
    edges = []
    for (lo, before), (hi, after) in pairwise(pairs):
        advance = timedelta(microseconds=hi - lo)
        if (hi <= lo or after <= before or hi - lo > proof.MAX_AGE_US
                or abs(after - before - advance) > timedelta(milliseconds=1)):
            issues.append("Gap or discontinuity in host UTC observations")
            return [], []
        utc = after.replace(second=0, microsecond=0)
        if before < utc and 0 <= lo < hi < end:
            edges.append(host_edge(utc, lo, hi))
    return pairs, edges


def observations(directory, events, totals, origin, end):
    """Only queue 3 event 304 signals DayTime. RSI at hmi.clock is a pointer."""
    probes = ("l4c.packet", "ipc.clock", "hmi.clock", "ipc.language", "language.set",
              "app.event", "frame.time")
    coverage = {name: dict(sampled=len(events[name]), total=totals[name]["count"],
                           mismatches=totals[name]["mismatches"]) if name in totals else None
                for name in probes}
    markers = {}
    for name, identifier in (("ipc.clock", 1), ("ipc.language", 50)):
        markers[name] = [dict(us=e["us"], n=e["n"], status=e["rbx"] & 255)
                         for e in events[name] if e["rcx"] == identifier and e["rbx"] is not None]
    markers["hmi.clock"] = [dict(us=e["us"], n=e["n"]) for e in events["hmi.clock"]]
    markers["language.set"] = [dict(us=e["us"], n=e["n"], code=e["rsi"] & 255)
                               for e in events["language.set"] if e["rsi"] is not None]
    markers["l4c.clock"] = [dict(us=e["us"], n=e["n"]) for e in events["l4c.packet"]
                            if e["rdi"] == 0x3d and e["rdx"] == 10]
    if "app.event" in totals:
        for queue, code in ((0, 828), (3, 303), (3, 304), (3, 144)):
            markers[f"app.event.{code}"] = [dict(us=e["us"], n=e["n"]) for e in events["app.event"]
                                            if e["r13"] == queue and e["rax"] == code]
    # Refresh builds also log settings-only ACKs, omitted by K28's timeline.
    acks = Counter()
    with (directory / "qemu.log").open(errors="replace") as stream:
        for line in stream:
            match = re.match(r"KSS (settings|instruments) us=(\d+) ", line)
            if match and 0 <= int(match[2]) - origin < end:
                acks[match[1]] += 1
    frames = [dict(n=e["n"], us=e["us"], ms=e["rax"]) for e in events["frame.time"]
              if e["rax"] is not None]
    return dict(coverage=coverage, ack_counts=dict(acks), markers=markers,
                frame_time=frame_span(frames)), frames


def frame_span(frames):
    if not frames:
        return None
    return dict(first=frames[0], last=frames[-1], samples=len(frames),
                elapsed_ms=frames[-1]["ms"] - frames[0]["ms"],
                regressions=sum(b["ms"] < a["ms"] for a, b in pairwise(frames)))


def adjacent(a, b):
    return b["latch"] == a["latch"] + 1 and 0 < b["us"] - a["us"] <= proof.MAX_AGE_US


def compare(edge, markers, stamp, fields):
    """Events inside the bracket have uncertain order relative to the minute edge."""
    lo, hi = edge["bracket_us"]
    prior = {name: [e for e in records if hi <= e["us"] <= stamp]
             for name, records in markers.items()}
    ipc = next((e["us"] for e in prior["ipc.clock"] if e["status"] == 0), None)
    hmi = next((e["us"] for e in prior["hmi.clock"] if ipc is not None and ipc <= e["us"]), None)
    day_time = next((e["us"] for e in prior.get("app.event.304", [])
                     if hmi is not None and hmi <= e["us"]), None)
    return dict(boundary_utc=edge["utc"], expected_fields=edge["expected_fields"],
                same_fields=fields == edge["expected_fields"],
                since_boundary_us=[stamp - hi, stamp - lo], markers=prior,
                ordered_us=dict(ipc_status_zero=ipc, hmi_clock=hmi, app_day_time=day_time))


def review(samples, pairs, edges, guest, frames):
    """A state needs two consecutive latches. Gaps and hidden clocks break the chain."""
    host = [t for t, _ in pairs]

    def witness(row):
        point = {k: v for k, v in row.items() if k != "clocks"}
        i = bisect_right(host, row["us"])
        if 0 < i < len(pairs):
            point["host_rome_bracket"] = [utc.astimezone(ROME).isoformat() for _, utc in pairs[i-1:i+1]]
        return point

    windows, changes = [], []
    runs = []
    for row in samples:
        if not runs or not adjacent(runs[-1][-1], row) or not same_state(runs[-1][0], row):
            runs.append([])
        runs[-1].append(row)
    for run in runs:
        first, last = run[0], run[-1]
        if len(run) < 2 or not any(first["clocks"].values()):
            continue
        visible = [key for key, value in first["clocks"].items() if value]
        exact = [key for key in visible if all(s["regions"][key]["reference"] for s in run)]
        crossed = []
        for edge in edges:
            lo, hi = edge["bracket_us"]
            if first["us"] <= lo < hi <= last["us"]:
                left = next(s for s in reversed(run) if s["us"] <= lo)
                right = next(s for s in run if s["us"] >= hi)
                crossed.append(dict(utc=edge["utc"], latches=[left["latch"], right["latch"]]))
        span = frame_span([f for f in frames if first["us"] <= f["us"] <= last["us"]])
        windows.append(dict(latches=len(run), visible=visible, first=witness(first), last=witness(last),
                            reference_clocks=exact, steady_across=crossed, frame_time=span))
    for before, after in pairwise(runs):
        old, new = before[-1], after[0]
        if len(before) < 2 or len(after) < 2 or not adjacent(old, new):
            continue
        fields = field_changes(old, new)
        if not any(fields.values()):
            continue
        paired = len(fields) == 2 and fields["center"] == fields["bottom"]
        edge = next((e for e in reversed(edges) if e["bracket_us"][0] < new["us"]), None)
        comparison = None
        if edge and before[0]["us"] <= edge["bracket_us"][0] and edge["bracket_us"][1] <= new["us"]:
            comparison = compare(edge, guest["markers"], new["us"], fields["center"] if paired else None)
        changes.append(dict(latches=[s["latch"] for s in (*before[-2:], *after[:2])],
                            fields=fields, paired=paired, host_comparison=comparison))
    return windows, changes


def recording(directory):
    manifest = proof.load(directory / "run.json")
    options = manifest["options"]
    if (options["name"] != directory.name or options["classic"] != "True"
            or options["synthetic"] != "False" or manifest["sha256"]["stage.initrd"] != SW0088):
        raise ValueError("Expected this session's SW0088 Classic recording")
    origin, evidence, rows = proof.recorded_events(directory)
    end, = (r["us"] for r in rows if r["name"] == "observation.end")
    launch, = (r["us"] for r in rows if r["name"] == "qemu.launch")
    if not launch <= 0 < end:
        raise ValueError("Invalid host observation interval")
    if evidence == "lifecycle":
        sites = (directory / "lifecycle.sites").read_bytes()
        if sha256(sites).hexdigest() != manifest["sha256"]["lifecycle.sites"]:
            raise ValueError("Lifecycle probe manifest mismatch")
    events = defaultdict(list)
    for row in rows:
        if 0 <= row["us"] < end:
            events[row["name"]].append(row)
    return origin, evidence, end, events


def snapshot(directory, latch):
    """Return a lossless A1 witness, including for a compressed or PNG-only recording."""
    origin, _, end, events = recording(directory)
    samples, _ = images(directory, events, origin, end, [])
    for row in samples:
        if row["latch"] == latch:
            return Image.fromarray(read_bgr(directory, row)[:, :, ::-1])
    raise ValueError(f"No verified A1 capture for latch {latch}")


def analyze(directory: Path) -> dict:
    origin, evidence, end, events = recording(directory)
    totals = proof.load(directory / "totals.json") if evidence == "lifecycle" else {}
    issues = []
    pairs, edges = host_minutes(directory, origin, end, issues)
    guest, frames = observations(directory, events, totals, origin, end)
    samples, coverage = images(directory, events, origin, end, issues)
    windows, changes = review(samples, pairs, edges, guest, frames)
    coverage["reference_latches"] = {name: sum(s["regions"][name]["reference"] is not None
                                              for s in samples) for name in AREAS}
    coverage["unclassified_latches"] = {
        key: [s["latch"] for s in samples if s["regions"][key]["bright"] and not s["clocks"][key]]
        for key in CLOCKS
    }
    both = [w for w in windows if len(w["visible"]) == 2]
    steady = sum(len(w["steady_across"]) for w in both if len(w["reference_clocks"]) == 2)
    paired = [c for c in changes if c["paired"]]
    coverage.update(stable_dual_latches=sum(w["latches"] for w in both),
                    dual_reference_minute_edges=steady,
                    paired_hour_changes=sum("hour" in c["fields"]["center"] for c in paired),
                    paired_minute_changes=sum(any(f.startswith("minute_") for f in c["fields"]["center"])
                                              for c in paired))
    return dict(run=directory.name, origin_us=origin, end_us=end, clock="CLOCK_MONOTONIC",
                timezone=ROME.key, host_samples=len(pairs), host_minutes=edges, evidence=evidence,
                guest=guest, a1=coverage, areas={k: v[0] for k, v in AREAS.items()},
                windows=windows, changes=changes, paired_changes=len(paired),
                m16="UNCONFIRMED", issues=issues,
                limits=["Only exact H4 crops identify text. Inspect both clocks, title, weekday and date.",
                        "UTC brackets describe the host. ACKs and hmi.clock do not contain the civil value.",
                        "A pair requires the same fields to change together, with two stable latches on each side.",
                        "Gaps, hidden digits or staggered updates can prevent a match. Review candidates with --png.",
                        "Event order cannot establish a common sample, M16 or delivery latency."])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--png", type=int, metavar="LATCH",
                        help="Stream the verified full A1 image as PNG to stdout instead of JSON")
    args = parser.parse_args()
    try:
        if args.png is None:
            print(json.dumps(analyze(args.directory), allow_nan=False, ensure_ascii=False))
        else:
            if sys.stdout.isatty():
                parser.error("Pipe PNG output to an image reader")
            snapshot(args.directory, args.png).save(sys.stdout.buffer, format="PNG")
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        if args.png is not None:
            parser.exit(1, f"civil_time: {error}\n")
        print(json.dumps(dict(m16="UNCONFIRMED", error=str(error))))
        raise SystemExit(1)
