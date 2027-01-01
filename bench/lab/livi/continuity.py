"""Audit every recorded A1 publication inside simulated content selections, including unassigned frames."""
import hashlib
import re

import numpy as np

from lab import plane_movie
from . import session
from .build import LAB, PROJECT, digest, locked, require

REGION = (691, 206, 539, 384)


def measure(content, start, end, rows, pixels):
    """Report edges separately. Time is the interval for which a published sample remained current."""
    gaps, blanks = [], []
    previous = current = last_publication = last_change = None
    samples = changes = 0
    for row in rows:
        at = row["monotonic_us"]
        if not start <= at < end:
            continue
        rgb, outside = pixels[row["sha256"]]
        samples += 1
        if current != rgb:
            if last_change is not None:
                gaps.append(at - last_change)
            last_change = at
            changes += 1
            current = rgb
        if rgb == b"":
            if not blanks or "restored" in blanks[-1]:
                blanks.append(dict(first=row["frame"], start_us=at, previous=previous, count=0,
                                   all_black=False))
            blanks[-1].update(last=row["frame"], count=blanks[-1]["count"]+1,
                              all_black=blanks[-1]["all_black"] or not outside)
        elif blanks and "restored" not in blanks[-1]:
            blanks[-1].update(restored=row["frame"], observed_us=at-blanks[-1]["start_us"])
        last_publication = at
        previous = row["frame"]
    if blanks and "restored" not in blanks[-1]:
        blanks[-1].update(restored=None, observed_us=last_publication-blanks[-1]["start_us"])
    for item in blanks:
        item["internal"] = item["previous"] is not None and item["restored"] is not None
    return dict(content=content, start_us=start, end_us=end, observed_publications=samples,
                changes_after_first=max(0, changes-1), max_change_gap_us=max(gaps, default=None),
                gaps_above_100ms=sum(x > 100_000 for x in gaps), blanks=blanks)


def audit(name):
    require(re.fullmatch(r"L[0-9]{3,5}", name), "Expected a closed lab run")
    root = PROJECT / ".local-mmi/linux/runs" / name
    dest = LAB / "evidence" / name
    result = session.file_json(dest / "result.json")
    path = root / "phone/phone-events.json"
    events = session.file_json(path)
    require(result["run"] == name == events[0]["run"] and events[0]["source"] == "SIMULATED"
            and events[0]["road"] is True and events[0]["live_bus"] is False
            and result["iphone"] is False and events[-1]["name"] == "phone.stopped",
            "Expected a closed, simulated projection session")
    selections = [(r["us"], r["content"]) for r in events if r["name"] == "projection.selected"]
    selections.append((next(r["us"] for r in reversed(events) if r["name"] == "phone.link.closed"), None))
    require(all(a[0] < b[0] for a, b in zip(selections, selections[1:])), "Unordered selections")
    with locked("benchmark"):
        rows, files = plane_movie.publications(root)
        require(rows and all(a["monotonic_us"] < b["monotonic_us"] for a, b in zip(rows, rows[1:])),
                "Unordered A1 timestamps")
        spans = [(content, start, end) for (start, content), (end, _) in zip(selections, selections[1:])
                 if content != "instruments"]
        require(spans and all(k in ("map", "phone", "video", "music") for k, _, _ in spans),
                "Unknown or empty content sequence")
        x, y, width, height = REGION
        pixels = {}
        for row in rows:
            key = row["sha256"]
            if key in pixels or not any(a <= row["monotonic_us"] < b for _, a, b in spans):
                continue
            raw = plane_movie.checked(files[key], key)
            image = np.frombuffer(raw, np.uint8).reshape((720, 1920, 4))[:, :, :3]
            roi = image[y:y+height, x:x+width].tobytes()
            black = roi.count(0) == len(roi)
            pixels[key] = (b"" if black else hashlib.sha256(roi).digest(), bool(image.any()) if black else None)
        windows = [measure(kind, start, end, rows, pixels) for kind, start, end in spans]
    blanks = [b for scene in windows for b in scene["blanks"]]
    inner = [b for b in blanks if b["internal"]]
    tails = [b for b in blanks if b["restored"] is None]
    return dict(run=name, ok=not blanks and all(w["observed_publications"] > 0 for w in windows),
                original_result=result["ok"], classification="HYBRID", source="SIMULATED",
                clock="CLOCK_MONOTONIC", roi_xywh=REGION, published_sha256=digest(root / "published.json"),
                selections_sha256=digest(path), distinct_rasters=len(pixels),
                publications=sum(w["observed_publications"] for w in windows), blank_intervals=len(blanks),
                blank_samples=sum(b["count"] for b in blanks), internal_intervals=len(inner),
                longest_internal_us=max((b["observed_us"] for b in inner), default=None),
                unrestored_intervals=len(tails),
                longest_unrestored_observed_us=max((b["observed_us"] for b in tails), default=None),
                blank_observed_us=sum(b["observed_us"] for b in blanks), windows=windows,
                scope="All-black ROI on published A1 within selected content. Edges are censored. "
                      "A static scene can have long change gaps. No physical panel or content attribution.")
