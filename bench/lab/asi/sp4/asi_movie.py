#!/usr/bin/env python3
"""Lossless A1 excerpt and optional playback copy. Run after asi_a1.py.

Keep the original publication clock to 1 ms. Coalesce only consecutive
identical rasters, retaining the final timestamp. No resizing or overlay.
"""
import argparse
from contextlib import nullcontext
from itertools import pairwise
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from PIL import Image

from asi_a1 import SIZE, archive, digest, lines, read, require, retention, save, sha256, va

FFMPEG = ["ffmpeg", "-nostdin", "-v", "error", "-filter_threads", "1", "-threads", "1"]


def timeline(root, out, report, temp):
    rows = read(root / "published.json")
    require(report["run"] == root.name and report["passed"] and not report["rejected_publications"]
            and len(rows) == report["verified_publications"], "Expected fully verified A1 publications")
    groups = {r["frame"]: r for r in rows}
    planes, issues = {}, []
    for suffix in va.RASTER_SUFFIXES:
        for path in root.glob("live-*" + suffix):
            frame = int(path.name.split("-")[1].split(".")[0])
            va.index_raster(path, planes, issues, groups[frame]["sha256"])
    require(not issues, str(issues))
    actions = [e for e in lines(out / "sequence.jsonl") if e["event"] == "menu"]
    start = next(e["host_us"] for e in actions if e["name"] == "Audio") - 4_000_000
    end = actions[-1]["host_us"] + 6_000_000
    selected = [r for r in rows if start <= r["monotonic_us"] <= end]
    changes = [selected[0]] + [b for a, b in pairwise(selected) if a["sha256"] != b["sha256"]]
    if changes[-1] != selected[-1]:
        changes.append(selected[-1])
    origin = selected[0]["monotonic_us"]
    stamps = [(r["monotonic_us"] - origin + 500) // 1000 for r in changes]
    require(all(b > a for a, b in pairwise(stamps)), "Non-monotonic A1 clip")
    records, spec = [], ["ffconcat version 1.0"]
    for i, (row, t) in enumerate(zip(changes, stamps)):
        key = row["sha256"]
        require(row["category"] == "HYBRID" and row["plane"] == "A1", "Unexpected plane")
        image = Image.frombytes("RGB", SIZE, va.pixels_for(planes, key), "raw", "BGRX")
        records.append(dict(pts_ms=t, frame=row["frame"], host_us=row["monotonic_us"],
                            bgrx_sha256=key, rgb_sha256=digest(image.tobytes())))
        if temp:
            image.save(temp / f"{i}.png")
            spec.extend([f"file {i}.png", "option framerate 1000"])
            if i+1 < len(stamps):
                spec.append(f"duration {(stamps[i+1]-t)/1000:.3f}")
    if temp:
        (temp / "input.ffconcat").write_text("\n".join(spec) + "\n")
    return dict(run=root.name, clock="CLOCK_MONOTONIC", publications=len(selected), frames=records,
                audit=sha256(out / "a1/report.json"), published=sha256(root / "published.json"))


def encode(folder, target, rgb):
    codec = (["-c:v", "libx264rgb", "-pix_fmt", "rgb24", "-crf", "0"] if rgb else
             ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "12"])
    subprocess.run([*FFMPEG, "-f", "concat", "-safe", "0", "-i", str(folder / "input.ffconcat"),
                    "-an", "-fps_mode", "passthrough", "-enc_time_base", "1:1000", *codec, "-bf", "0",
                    "-threads", "2", "-preset", "fast", "-video_track_timescale", "1000",
                    "-movflags", "+faststart", str(target)], check=True)


def check(path, frames, rgb):
    info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
        "stream=codec_name,time_base,width,height,pix_fmt:frame=pts", "-of", "json", str(path)]))
    stream, = info["streams"]
    require(stream["codec_name"] == "h264" and (stream["width"], stream["height"]) == SIZE
            and stream["time_base"] == "1/1000" and [f["pts"] for f in info["frames"]] == [f["pts_ms"] for f in frames],
            "Frame count, resolution or timing mismatch")
    if rgb:
        with subprocess.Popen([*FFMPEG, "-i", str(path), "-pix_fmt", "rgb24", "-threads", "1",
                               "-fps_mode", "passthrough", "-enc_time_base", "1:1000", "-f", "rawvideo", "-"], stdout=subprocess.PIPE) as proc:
            for frame in frames:
                raw = proc.stdout.read(SIZE[0] * SIZE[1] * 3)
                require(digest(raw) == frame["rgb_sha256"], f"Decoded RGB differs at {frame['frame']}")
            require(not proc.stdout.read(1) and proc.wait() == 0, "Invalid recording length")
    return dict(sha256=sha256(path), pixel_format=stream["pix_fmt"], checked_rgb=rgb)


def export(run, verify):
    root, out = archive(run, verify)
    retention.check_run(root)
    dest = out / "movie"
    require(dest.is_dir() == verify, "Use --verify for an existing recording")
    workdir = nullcontext(dest) if verify else tempfile.TemporaryDirectory(dir=out, prefix="movie-work-")
    with workdir as work:
        temp = Path(work)
        build = dest if verify else temp / "movie"
        if not verify:
            build.mkdir()
        doc = timeline(root, out, read(out / "a1/report.json"), None if verify else temp)
        doc["video"] = {}
        for file, rgb in (("a1-rgb.mp4", True), ("a1.mp4", False)):
            if not verify:
                encode(temp, build / file, rgb)
            doc["video"][file] = check(build / file, doc["frames"], rgb)
        if verify:
            require(read(build / "timeline.json") == doc, "Movie manifest mismatch")
        else:
            save(build / "timeline.json", doc)
            build.rename(dest)
    print(f"{run}: {doc['publications']} A1 publications, {len(doc['frames'])} timed frames, "
          f"{doc['frames'][-1]['pts_ms']} ms, lossless RGB and playback timing verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    require(re.fullmatch(r"L9[0-9]{2}", args.run), "Expected an L9xx run")
    os.umask(0o077)
    export(args.run, args.verify)
