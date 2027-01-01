#!/usr/bin/env python3
"""Export an A1-only video from a closed cluster experiment.

Use the full publication log, including failed matches, inside the chosen
interval. Never mix source pictures into the archived A1 planes.
For paired P3853 runs use --frames FIRST LAST for an inclusive interval
or omit it to preserve the observation window. For a standalone bus recording
without TCG observation, --bus-only exports confirmed A1 publications and
does not attest to the source pictures or K28. Use projection_proof.py for
source, texture and DMA attribution.
"""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile
import zlib

import numpy as np

if __package__:
    from . import capture, projection_proof as proof, sampling
else:
    import capture
    import projection_proof as proof
    import sampling


def load(root, name):
    return json.loads((root / name).read_bytes())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def publications(root):
    rows = load(root, "published.json")
    meta = load(root, "recording.json")
    receipt = (root / "plane-confirmations.json").read_bytes()
    require(meta["confirm_plane"] and sha256(receipt).hexdigest() == meta["plane_confirmations"]["sha256"],
            "Plane confirmation digest mismatch")
    receipt = json.loads(receipt)
    require(receipt["run"] == root.name and receipt["clock"] == "CLOCK_MONOTONIC"
            and len(rows) == meta["publications"], "Wrong run or publication count")
    frames = {}
    previous = None
    for row, item in zip(rows, receipt["samples"], strict=True):
        state = item["state"]
        frame = row["frame"]
        require(row["plane"] == "A1" and row["category"] == "HYBRID" and state["planeEnables"] == ["A1"]
                and state["mode"] == "pixels" and not state["blockedMask"]
                and state["different"] == row["different"] > 0 and state["frame"] == frame
                and item["start_us"] == row["plane_sample_us"] <= item["stop_us"]
                <= row["monotonic_us"] <= row["host_us"]
                and all(row[k] == item[k] for k in ("host_us", "monotonic_us", "sha256")),
                f"Inconsistent A1 confirmation at frame {frame}")
        if previous:
            require(frame > previous["frame"] and row["host_us"] > previous["host_us"],
                    "Non-increasing publication")
        previous = row
        frames.setdefault(row["sha256"], root / f"live-{frame:06}.bgrx.zlib")
    return rows, frames


def checked(path, digest):
    raw = capture.decode(path if path.is_file() else path.with_suffix(""))
    require(sha256(raw).hexdigest() == digest, f"Bad publication SHA-256 for {path.name}")
    return raw


def match_video(root, publications):
    """Recheck the player's raw pairs independently with the M14 sampling model."""
    by_latch = {r["latch"]: r for r in publications}
    with (root / "video-a1.csv").open() as stream:
        observed = {int(r["latch"]): r for r in csv.DictReader(stream)}
    with (root / "video-sent.csv").open() as stream:
        sent = {int(r["raster"]): r for r in csv.DictReader(stream)}
    matches = []
    for latch, row in observed.items():
        if row["new"] != "1":
            continue
        entry = sent[int(row["raster"])]
        require(row["active"] == row["proven"] == row["verified"] == "1"
                and row["picture"] == entry["picture"]
                and int(row["marker"]) == int(row["picture"]) % 4096
                and int(row["latch_us"]) == by_latch[latch]["latch_us"]
                and int(row["latch_us"]) - int(entry["sent_us"]) == int(row["latency_us"])
                and 0 <= int(row["latency_us"]) < 2_500_000, f"Invalid marker timing at {latch}")
        matches.append((latch, int(row["latency_us"])))
    require(len(matches) > 1, "No moving video on the A1 plane")
    w, scale, costs, pipeline = sampling.pipeline(root)
    coords, _ = sampling.geometry(w, scale, True, costs)
    checks = []
    for pair in load(root, "video-proofs.json"):
        stem = pair["file"]
        require(re.fullmatch(r"a1-[0-9]+", stem), "Invalid pair filename")
        row = by_latch[pair["latch"]]
        a1 = checked(root / (stem + ".bgrx.zlib"), row["sha256"])
        x, y, width, height = pair["area"]
        require(0 <= x < x+width <= 1920 and 0 <= y < y+height <= 720, "Bad source area")
        source = zlib.decompressobj()
        tile = source.decompress((root / (stem + "-source.bgrx.zlib")).read_bytes(), width*height*4 + 1)
        observation = observed[pair["latch"]]
        require(source.eof and not source.unused_data and len(tile) == width*height*4
                and zlib.crc32(tile) == pair["source_crc32"] and pair["dma_pages"] == 1350
                and pair["proven"] and pair["latch_us"] == row["latch_us"]
                and int(observation["raster"]) == pair["raster"] and observation["new"] == "1"
                and int(observation["picture"]) == pair["film_picture"]
                and zlib.crc32(a1) == pair["crc32"] == pair["scan_crc"] == pair["target_crc"]
                == int(observation["scan_crc"]), f"Invalid source or A1 CRC for {stem}")
        canvas = np.zeros((720, 1920, 4), np.uint8)
        canvas[y:y+height, x:x+width] = np.frombuffer(tile, np.uint8).reshape(height, width, 4)
        expected = sampling.quantize(sampling.filtered(canvas[:, :, 2::-1], coords)[0], True)
        actual = proof.rgb(a1)[sampling.ROI]
        # Report both the original M14 rectangle and its centre. Classic dials
        # may shade the left and right ends of a full-width video.
        checks.append(dict(latch=row["latch"], frame=row["frame"], raster=pair["raster"],
                           film_picture=pair["film_picture"], area=pair["area"],
                           player=sampling.compare(expected, actual),
                           centre=sampling.compare(expected[:, 21:-22], actual[:, 21:-22])))
    delays = np.array([delay / 1000 for _, delay in matches])
    return dict(pipeline=pipeline, matches=len(matches), sent=len(sent), pairs=checks,
                first=matches[0][0], last=matches[-1][0], clock="CLOCK_MONOTONIC",
                player_xywh=[691, 206, 539, 384], centre_xywh=[712, 206, 496, 384],
                latency_ms=dict(median=float(np.median(delays)), p95=float(np.percentile(delays, 95))))


def export(root, out, *, first=None, last=None, frame_range=None, bus_only=False, navigation=False):
    root = root.resolve(strict=True)
    require(not out.exists() and not out.resolve().is_relative_to(root), "Use a new directory outside the run")
    def evidence():
        observed = proof.retention.snapshot(root, bus_timing=bus_only, navigation=navigation)
        return {path: proof.retention.stamp(info) for path, info in observed.items()}

    before = evidence()
    if not bus_only:
        proof.retention.check_run(root)
    rows, files = publications(root)
    end, = [t for t, name in load(root, "host.json") if name == "observation.end"]
    args = load(root, "experiment.json")["args"]
    options = load(root, "run.json")["options"]
    require(args["name"] == root.name and options["name"] == root.name and re.fullmatch(r"L\d{3,5}", root.name),
            "Run metadata mismatch")
    paired = args["standalone"] in (False, "False")
    if navigation:
        require(not bus_only and args["standalone"] == "True" and args.get("mmi_peer") == "navigation"
                and args.get("bap_nodes") == "True" and args.get("live_bus") == "False"
                and args["observer"] == options["observer"] == "full", "Expected a closed GNAV run")
    if bus_only:
        resource = load(root, "resources.json")
        require(not paired and args["live_bus"] == "True" and load(root, "recording.json")["live_bus"]
                and args["observer"] == options["observer"] == "none"
                and resource["result"] == "closed" and resource["start_us"] <= rows[0]["monotonic_us"]
                and end <= resource["end_us"] and rows[-1]["host_us"] <= resource["end_us"],
                "Expected a closed, uninstrumented standalone bus recording")
    if paired or navigation:
        capture.publication_planes(root, load(root, "planes.json"), rows)
        require(first is None and last is None, "Use --frames for paired or GNAV experiments")
    # A latch can finish copying after the run's stop timestamp. It is not a timed picture.
    observed = [r for r in rows if r["host_us"] < end]
    require(len(observed) > 1, "Insufficient publications before observation.end")
    if paired or navigation or bus_only and first is None and last is None:
        frame_range = frame_range or (observed[0]["frame"], observed[-1]["frame"])
    report = dict(run=root.name, plane="A1", original_firmware="SW0088",
                  source="P3853 bench. Individual inputs not attributed here." if paired else "SIMULATED",
                  reported={name: load(root, name+".json")["passed"] for name in ("capture", "composite", "rendering")
                            if (root / (name+".json")).is_file()},
                  publications=len(rows), clock="CLOCK_MONOTONIC", observation_end_us=end,
                  after_end=[r["frame"] for r in rows[len(observed):]], observer=args["observer"])
    if bus_only:
        report["scope"] = "A1 bus pixels, SHA-256 and publication timing only. No K28 or source attribution."
    if navigation:
        report["scope"] = "GNAV A1 pixels and publication timing. Source attribution requires a separate map audit."
    require(not (frame_range and (first is not None or last is not None)), "Select either frames or latches")
    if not bus_only and (root / "video-a1.csv").is_file():
        video = report["video"] = match_video(root, rows)
        first, last = first or video["first"], last or video["last"]
    field = "frame" if frame_range else "latch"
    if frame_range:
        first, last = frame_range
    if first is None or last is None:
        raise ValueError("Select the first and last latches")
    selected = [r for r in observed if first <= r[field] <= last]
    require(len(selected) > 1 and selected[0][field] == first and selected[-1][field] == last,
            "Range outside the confirmed A1 publications")
    end = next((r["host_us"] for r in observed if r[field] > last), end)
    report["selection"] = dict(field=field, first=first, last=last)
    out.parent.mkdir(parents=True, exist_ok=True)
    frames = []
    with tempfile.TemporaryDirectory(dir=out.parent) as folder:
        tmp = Path(folder)
        for r in selected:
            key = r["sha256"]
            if frames and frames[-1]["sha256"] == key:
                continue
            raw = checked(files[key], key)
            proof.save_png(tmp, r["frame"], raw)
            frames.append(dict(publication_frame=r["frame"], published_us=r["host_us"],
                               latch=r.get("latch"), sha256=key))
        require(len(frames) >= 2, "Unchanged A1 pixels")
        result = proof.movie(tmp, frames, end)
        result["max_gap_ms"] = max(b["published_us"] - a["published_us"] for a, b in zip(frames, frames[1:])) / 1000
        gaps = [b["host_us"] - a["host_us"] for a, b in zip(selected, selected[1:])]
        result["publication_gaps_us"] = proof.summary(gaps)
        result["publication_gaps_over_100ms"] = sum(x > 100_000 for x in gaps)
        result["fps"] = len(frames) * 1e6 / result["duration_us"]
        result["fps_scope"] = "Encoded pictures per host second, merging consecutive identical publications."
        result["confirmed_publications"] = len(selected)
        require(before == evidence(), "Recording changed during export")
        ready = tmp / "verified"
        ready.mkdir(mode=0o700)
        for frame in (frames[0], frames[len(frames)//2], frames[-1]):
            file = tmp / f"a1-{frame['publication_frame']:06}.png"
            if file.exists():
                file.rename(ready / file.name)
        (tmp / "a1.mp4").rename(ready / "a1.mp4")
        report["movie"] = result
        (ready / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
        ready.rename(out)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--first", type=int)
    parser.add_argument("--last", type=int)
    parser.add_argument("--bus-only", action="store_true", help="Export A1 only from a closed --observer none live bus")
    parser.add_argument("--navigation", action="store_true", help="Export a closed standalone GNAV run with BAP logs")
    parser.add_argument("--frames", type=int, nargs=2, metavar=("FIRST", "LAST"),
                        help="Use inclusive publication frame numbers instead of latches")
    args = parser.parse_args()
    result = export(args.run.resolve(strict=True), args.out, first=args.first, last=args.last, frame_range=args.frames,
                    bus_only=args.bus_only, navigation=args.navigation)
    print(json.dumps({k: v for k, v in result["movie"].items() if k != "frames"}))
