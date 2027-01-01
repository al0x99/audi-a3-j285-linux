"""Audit simultaneous player pixels and moving needles in one closed recording.

    python -B lab/dual_display.py L087 --require classic72hold passion72 urban118 passion118 passion0
    python -B lab/dual_display.py L113 --central .local-mmi/linux/qa/L113-pxdiag6/calibration.json

The original menu request starts each window. The next request closes it
before its click or acknowledgement. No home-to-Audio edge is inferred from
an already active cluster. Times are CLOCK_MONOTONIC us relative to origin_us.
An exit code of 0 verifies dynamic A1 composition and the required controls,
1 means insufficient evidence, 2 invalid input. Neither an A1 publication
nor a BrowserFpk upload timestamps a central-display frame. Output is JSON.
--central audits central_measure.py reports using absolute host microseconds
and click-relative differences. Browser labels can only be rechecked with
retained PNGs. With vehicle_input, click_result keeps the USB verdict. A
combined pass also requires the viewer command, SPI, KSS and moving Classic
needles in distinct verified A1 frames displaying the new title.
"""
import argparse
import base64
from bisect import bisect_right
from collections import Counter
from functools import lru_cache
from hashlib import sha256
import io
import json
from pathlib import Path
import re
from zlib import error as ZlibError

import numpy as np
from PIL import Image

if __package__:
    from . import dials, media_proof, proof, retention, sampling, sync, transition, video_audit as va
else:
    import dials, media_proof, proof, retention, sampling, sync, transition, video_audit as va


def rgb(raw):
    return np.frombuffer(raw, np.uint8).reshape(720, 1920, 4)[:, :, 2::-1]


def digest(image):
    return sha256(image.tobytes()).hexdigest()


def history(root, file, samples=False):
    rows, status = sync.read_rows(root / file, samples=samples)
    va.check(status == "ok", f"Missing or invalid history: {file}")
    return rows


def lookup(events):
    times = {}

    def last(name, stamp):
        if name not in times:
            times[name] = [e["us"] for e in events[name]]
        i = bisect_right(times[name], stamp)
        return events[name][i - 1] if i else {}
    return last


def selections(browser, origin, end, pubs, displays, last):
    clicks = [r for r in browser if r["event"] == "click"]
    starts = [r["requested_us"] - origin for r in clicks]
    publication_times = [p["published_us"] for p in pubs]
    windows = []
    for i, (r, start) in enumerate(zip(clicks, starts)):
        stop = starts[i + 1] if i + 1 < len(starts) else end
        click = r["host_us"] - origin
        va.check(type(start) is int and 0 <= start <= click < stop, "Ambiguous or overlapping menu requests")
        if r["menu"] != "Audio":
            continue
        j = bisect_right(publication_times, start - 1)
        prior = pubs[j - 1] if j else None
        matched = [e for e in displays if start <= e["us"] < stop]
        windows.append(dict(request_us=start, click_us=click, stop_us=stop,
                            display_us=matched[0]["us"] if len(matched) == 1 and matched[0]["rsi"] == 32 else None,
                            prior_publication=prior and prior["publication_frame"],
                            prior_context=prior and last("cluster.context", prior["us"]).get("rsi")))
    return windows


def candidate(last, pub, window, wrappers, source, paired, origin):
    """Select the texture before inspecting its pixels. Repeats never backdate a request."""
    t, start = pub["us"], window["request_us"]
    request, context = last("sync.display", t), last("cluster.context", t)
    if not (request.get("rsi") == context.get("rsi") == 32 and request["us"] == window["display_us"]
            and all(re.fullmatch(side + va.UART, last(side, t).get("name", "")) for side in ("MMI", "J285"))):
        return "audio_state"
    gate, visible = last("media.visibility.gates", t), last("media.visibility.result", t)
    if (visible.get("rcx") != 1 or gate.get("n") != visible["n"] or gate["us"] < start
            or tuple(gate[k] for k in ("rdi", "rsi", "rdx", "rax")) != (4, 4, 1, 1)):
        return "visibility"
    swap, esel, render = (last(k, t) for k in ("swap.result", "esel.swap.result", "render.result"))
    if (not all((swap, esel, render)) or not swap["n"] == esel["n"] == render["n"]
            or (swap["rax"], esel["rax"], render["rax"]) != (1, 1, 0)
            or not swap["us"] <= esel["us"] <= render["us"] < t):
        return "swap"
    texture, result = (last(k, swap["us"]) for k in ("lvds.texture.result", "video.result"))
    seq = wrappers.get(texture.get("us"))
    if (seq is None or result.get("n") != texture["n"] or result["rax"] != 1
            or not texture["us"] <= result["us"] < swap["us"]):
        return "texture"
    offer, record = source[seq], paired[seq]
    if not record.get("fresh") or offer.get("video_screen") != media_proof.PLAYER:
        return "non_player"
    captured = offer["video_host_us"] - origin
    if (captured < max(window["click_us"], request["us"], last("csi.start", t)["us"])
            or not captured <= offer["host_us"] - origin <= offer["sent_us"] - origin <= record["dma_us"]
            or not record["dma_us"] <= record["us"] <= record["last_us"] <= texture["us"]
            or t - record["dma_us"] > va.AGE):
        return "transport_time"
    return dict(seq=seq, capture=offer["video_capture"], video_id=offer["video_id"],
                csi_sha256=offer["video_sha256"], capture_us=captured, dma_us=record["dma_us"],
                texture_us=texture["us"], swap_us=swap["us"], context_us=context["us"],
                display_us=request["us"], capture_to_latch_us=t - captured,
                capture_to_publication_us=pub["published_us"] - captured)


def project(root, rasters, report):
    w, scale, costs, pipeline = sampling.pipeline(root)
    coords, stats = sampling.geometry(w, scale, True, costs)
    va.check(stats["matching_cost_samples"] == pipeline["active_samples"] > 0, "Inconsistent raster geometry")
    report.update(pipeline=pipeline, geometry=stats)

    @lru_cache(maxsize=4)
    def prediction(key):
        image = rgb(va.pixels_for(rasters, key))
        color, mixed = sampling.filtered(image, coords)
        projected = sampling.quantize(color, True)
        return projected, mixed, sampling.compare(projected, image[sampling.ROI])["different_pixels"]
    return prediction


def measure(root, trace, report):
    events, source, paired, wrappers, rasters, planes, groups, _, pubs = trace
    origin = report["origin_us"]
    owners = media_proof.ownership(events, source, paired, wrappers, groups, origin)
    report["strict_context_owners"] = len(owners)
    last = lookup(events)
    by_time = {stamp: seq for seq, stamp in wrappers.items()}
    browser = history(root, "browser.jsonl")
    samples = history(root, "fpk-samples.jsonl", True)
    sample_times = [r["host_us"] for r in samples]
    windows = selections(browser, origin, report["end_us"], list(pubs.values()), events["sync.display"], last)
    report["audio_windows"] = windows
    prediction = project(root, rasters, report)
    excluded, records = Counter(), {}

    @lru_cache(maxsize=3)
    def plane(key):
        raw = va.pixels_for(planes, key)
        return rgb(raw)[sampling.ROI], dials.read(raw)

    for latch, group in groups.items():
        pub, t = group[0], group[0]["us"]
        window = next((w for w in windows if w["click_us"] <= t < w["stop_us"]), None)
        if not window:
            continue
        if pub["published_us"] >= window["stop_us"]:
            excluded["published_after_next_request"] += 1
            continue
        row = candidate(last, pub, window, by_time, source, paired, origin)
        if isinstance(row, str):
            excluded[row] += 1
            continue
        pos = bisect_right(sample_times, origin + t) - 1
        if pos < 0 or not media_proof.confirmed_audio(samples[pos], origin + t, samples, sample_times):
            excluded["fpk"] += 1
            continue
        expected, mixed, direct = prediction(row["csi_sha256"])
        actual, needles = plane(pub["sha256"])
        score = sampling.compare(expected, actual)
        if not mixed or not direct or score["different_pixels"]:
            excluded["non_discriminating_or_different_rgb"] += 1
            continue
        prior = records.get(latch - 1)
        same = (prior and prior["request_us"] == window["request_us"]
                and prior["capture"] == row["capture"] and prior["csi_sha256"] == row["csi_sha256"]
                and 0 < t - prior["us"] <= va.AGE)
        fresh = row["capture_to_publication_us"] <= va.AGE
        if not fresh and not same:
            excluded["unanchored_hold"] += 1
            continue
        previous = groups.get(latch - 1)
        changed = (sampling.compare(expected, plane(previous[0]["sha256"])[0])["different_pixels"]
                   if previous else None)
        admitted = [p for p in group if p["published_us"] < window["stop_us"]]
        records[latch] = dict(row, latch=latch, us=t, request_us=window["request_us"], stop_us=window["stop_us"],
                              frame=pub["publication_frame"], published_us=pub["published_us"],
                              publications=len(admitted), last_published_us=admitted[-1]["published_us"],
                              last_frame=admitted[-1]["publication_frame"],
                              a1_sha256=pub["sha256"], crc32=pub["crc32"], dma=pub["dma"]["dma"],
                              a1_file=planes[pub["sha256"]][0].name, csi_file=rasters[row["csi_sha256"]][0].name,
                              score=score, previous_different_pixels=changed, direct_different_pixels=direct,
                              body_sha256=digest(actual), needles=needles, age="fresh" if fresh else "held",
                              anchor=prior["anchor"] if same else latch, strict_context=latch in owners)
    report.update(excluded=dict(excluded), records=list(records.values()))
    return records, prediction, samples, sample_times


def summary(rows):
    return dict(first=rows[0]["latch"], last=rows[-1]["latch"], first_us=rows[0]["us"], last_us=rows[-1]["us"],
                first_frame=rows[0]["frame"], last_frame=rows[-1]["last_frame"],
                latches=len(rows), publications=sum(r["publications"] for r in rows),
                distinct_a1=len({r["a1_sha256"] for r in rows}), distinct_bodies=len({r["body_sha256"] for r in rows}),
                fresh=sum(r["age"] == "fresh" for r in rows), held=sum(r["age"] == "held" for r in rows),
                max_capture_to_first_publication_us=max(r["capture_to_publication_us"] for r in rows),
                max_capture_to_publication_us=max(r["last_published_us"] - r["capture_us"] for r in rows))


def held_spans(records):
    groups = {}
    for row in records.values():
        groups.setdefault(row["anchor"], []).append(row)
    return [dict(summary(rows), video_id=rows[0]["video_id"], csi_file=rows[0]["csi_file"])
            for rows in groups.values() if rows[-1]["age"] == "held"]


def motions(events, records, origin, end):
    """Bound a needle sweep from the first latch after SPI ACK to first arrival."""
    requests, acks = events["vehicle.request"], events["vehicle.spi_ack"]
    wire = [e for e in events["kss.instruments"] if e["command"]]
    va.check(len({e["instance"] for e in requests}) <= 1
             and list(dict.fromkeys(e["command"] for e in wire)) == [r["seq"] for r in requests]
             and all(a["command"] <= b["command"] for a, b in zip(wire, wire[1:])),
             "Inconsistent KSS request sequence")
    results = []
    for i, request in enumerate(requests):
        seq = request["seq"]
        stop = requests[i + 1]["issued_us"] - origin if i + 1 < len(requests) else end
        goal = proof.angles_for(request["speed_kmh"], request["tach_rpm"])
        ack, = [a for a in acks if a["seq"] == seq]
        payload = [e for e in wire if e["command"] == seq]
        va.check(all(ack.get(k) == request.get(k) for k in ("instance", "speed_kmh", "tach_rpm", "key"))
                 and request["issued_us"] - origin <= request["us"] <= ack["us"] < stop
                 and request["issued_us"] - origin <= payload[0]["us"] <= ack["us"]
                 and all((e["speed"], e["rpm"]) == (request["speed_kmh"], request["tach_rpm"]) for e in payload),
                 f"Unverified vehicle input {seq}")
        result = dict(seq=seq, ack_us=ack["us"], status="unproven", dynamic=False)
        results.append(result)
        block = []
        for event in events["gpu.present"]:
            if event["us"] <= ack["us"]:
                continue
            latch = event["latch"]
            row = records.get(latch)
            if (not row or row["published_us"] >= stop or row["request_us"] > ack["us"]
                    or (not block and row["us"] - ack["us"] > va.AGE)
                    or not all(row["needles"].get(k) for k in goal)
                    or (block and (latch != block[-1]["latch"] + 1 or row["us"] - block[-1]["us"] > va.AGE))):
                break
            block.append(row)
            if all(abs(row["needles"][k]["angle"] - goal[k]) <= proof.TOLERANCE_DEG for k in goal):
                changes = {k: len({r["needles"][k]["angle"] for r in block}) for k in goal}
                deltas = {k: round(row["needles"][k]["angle"] - block[0]["needles"][k]["angle"], 4)
                          for k in goal}
                stats = summary(block)
                result.update(stats, status="observed", needle_positions=changes, angle_change_deg=deltas,
                              dynamic=all(abs(v) > 2 * proof.TOLERANCE_DEG for v in deltas.values())
                              and stats["distinct_bodies"] > 1
                              and stats["held"] == 0)
                break
    return results


def controls(root, required, trace, measured, origin):
    records, prediction, samples, times = measured
    _, _, _, _, rasters, planes, _, published, pubs = trace
    results, targets = {}, {}
    for name in required:
        va.check(re.fullmatch(r"[a-zA-Z0-9_-]+", name), "Expected a control stem")
        path = root / "controls" / (name + ".json")
        control = proof.load(path)
        meta = control["meta"]
        frame = meta["frame"]
        pub = pubs.get(frame)
        row = pub and records.get(pub["latch"])
        out = results[name] = dict(frame=frame, status="unverified")
        if not row or pub["published_us"] >= row["stop_us"]:
            continue
        va.check(meta.items() <= published[frame].items() and meta["plane"] == "A1" and meta["category"] == "HYBRID"
                 and pub["sha256"] == row["a1_sha256"], f"Wrong A1 metadata: {name}")
        image = rgb(va.pixels_for(planes, pub["sha256"]))
        with Image.open(path.with_suffix(".png"), formats=["PNG"]) as png:
            va.check(png.size == (1920, 720) and png.mode == "RGB" and png.tobytes() == image.tobytes(),
                     f"Control differs from A1: {name}")
        if not media_proof.confirmed_audio(control.get("fpk"), origin + pub["metadata_us"], samples, times):
            continue
        target = image[sampling.ROI].copy()
        targets[name] = target
        age = pub["published_us"] - row["capture_us"]
        shifted = image[sampling.TOP:sampling.BOTTOM, sampling.LEFT - 1:sampling.RIGHT - 1]
        out.update(latch=pub["latch"], csi_file=row["csi_file"], video_id=row["video_id"], seq=row["seq"],
                   capture_to_publication_us=age, age="fresh" if age <= va.AGE else "held",
                   shifted_different_pixels=sampling.compare(target, shifted)["different_pixels"])
    # All other archived digests are negatives, never alternative owners.
    for key in rasters if targets else ():
        image, _, _ = prediction(key)
        for name, target in targets.items():
            out = results[name]
            if records[out["latch"]]["csi_sha256"] != key:
                errors = sampling.compare(image, target)["different_pixels"]
                if errors < out.get("next_best_errors", target.size):
                    out.update(next_best_errors=errors, alternative=rasters[key][0].name)
    for out in results.values():
        if out.get("next_best_errors") and out["shifted_different_pixels"]:
            out["status"] = "verified"
    return results


def central(root, trace, records, origin, viewer):
    """Keep operator annotations and viewer scans separate from display timing."""
    published, pubs = trace[-2:]
    result = dict(frame_us=None, latency_us=None, status="independent_timestamp_unavailable", ui_samples=[])
    if (root / "ui-trial.jsonl").is_file():
        for row in history(root, "ui-trial.jsonl"):
            if not row.get("action", "").startswith(("before-MMI-", "after-MMI-")):
                continue
            meta = row["meta"]
            frame = meta["frame"]
            va.check(meta.items() <= published[frame].items() and published[frame]["host_us"] <= row["host_us"],
                     "UI annotation does not refer to an existing A1 frame")
            result["ui_samples"].append(dict(action=row["action"], us=row["host_us"] - origin,
                                             a1_frame=frame, dma_verified=frame in pubs))
    if viewer:
        filename, scan = viewer
        va.check(re.fullmatch(r"[a-zA-Z0-9_-]+\.png", filename), "Expected an archived viewer PNG")
        with retention.reader(root / filename) as stream:
            fingerprint = sha256(stream.read()).hexdigest()
            stream.seek(0)
            with Image.open(stream, formats=["PNG"]) as image:
                size = image.size
                image.verify()
        pub = pubs[int(scan)]
        row = records.get(pub["latch"])
        result["viewer"] = dict(file=filename, sha256=fingerprint, size=size, association="manual_scan_label",
                                a1_frame=pub["publication_frame"], a1_publication_us=pub["published_us"],
                                latch=pub["latch"], a1_sha256=pub["sha256"],
                                player_verified=bool(row and pub["published_us"] < row["stop_us"]))
    return result


def click_grid(data, meter, first, stop):
    """Recompute the trusted pointer bracket and both independent observation schedules."""
    events, calibration, action = data["events"], data["calibration"], data["action_us"]
    va.check(all(type(t) is int for row in calibration for t in row)
             and all(type(t) is int for t in action)
             and all(type(t) is int for row in events for t in row[2:]), "Non-integer event time")
    bounds = meter.event_bounds(calibration, action, events)
    va.check(data["event_us"] == bounds and all(type(t) is int for pair in data["event_us"].values()
                                               for t in pair), "Click calibration mismatch")
    click = bounds["click"]
    stop = min(stop, click[0] + meter.WINDOW_US)
    usb, samples = data["usb"], data["samples"]
    va.check(len(usb) == 5 and not data.get("usb_incomplete") and len(samples) >= 3,
             "Incomplete USB or viewer grid")
    old, new = meter.OLD, meter.NEW
    negative, before = data["list"], samples[0]
    actions = data["preparation"]
    opened = actions.index("open_list")
    setup = actions[:opened]
    va.check(setup in ([], ["home_media"], ["close_welcome", "home_media"],
                       ["close_welcome"], ["home_media", "close_welcome"])
             and actions[opened+1:] in ([], ["wheel"], ["wheel", "drag"]), "Unknown queue preparation")
    if "home_media" in setup:
        va.check(usb[0]["us"][1] <= data["home_ready_us"] <= data["media_entered_us"]
                 <= before["a1"]["us"][0], "Media entry outside setup")
    if "welcome_us" in data or (setup and setup[-1] == "close_welcome"):
        start, end = data["welcome_us"]
        late = setup == ["home_media", "close_welcome"]
        earliest = data["media_entered_us"] if late else data.get("home_ready_us", usb[0]["us"][1])
        latest = data["media_entered_us"] if setup == ["close_welcome", "home_media"] else before["a1"]["us"][0]
        va.check("close_welcome" in setup and type(start) is type(end) is int
                 and usb[0]["us"][1] <= earliest <= start < end <= latest, "Welcome outside setup")
    va.check(usb[0]["us"][1] <= before["a1"]["us"][0]
             and before["cluster_pixels"]["us"][1] <= usb[1]["us"][0]
             and usb[1]["us"][1] <= negative["a1"]["us"][0]
             and negative["cluster_pixels"]["us"][1] <= calibration[0][0]
             and calibration[1][2] <= samples[1]["a1"]["us"][0]
             and samples[-1]["cluster_pixels"]["us"][1] <= stop
             and negative["a1"]["track"] == old and all(s["track"] != new for s in negative.values()),
             "Invalid list control or sampling window")
    prior, track = first, old
    for i, row in enumerate(usb):
        begin, end = row["us"]
        current, position, duration = row["track"], row["position_s"], row["duration_s"]
        va.check(all(type(t) is int for t in (begin, end, current, position, duration))
                 and prior <= begin < end <= stop and current in (old, new)
                 and duration == meter.playback._TRACKS[current - 1][1] and 0 <= position <= duration,
                 f"Invalid USB sample {i}")
        if i >= 2:
            va.check(begin >= action[1] + (450_000, 2_100_000, 3_100_000)[i-2], "Early USB sample")
        va.check((current == old == track and row["state"] == "PAUSED" and position == usb[0]["position_s"])
                 or (i >= 2 and current == new and row["state"] == "PLAYING"), "USB state or track mismatch")
        prior, track = end, current
    rebuilt = dict(samples=samples, usb=usb, event_us=bounds, action_us=action)
    va.check(meter.summarize(rebuilt) and all(data[k] == rebuilt[k] for k in ("timing", "evidence")),
             "Incomplete, inconsistent or reverted transition")
    for key, edge in rebuilt["timing"].items():
        # An isolated hit before an unknown sample cannot date a sustained transition.
        partner = {"central_pixels": "central_dom", "cluster_pixels": "a1"}.get(key, key)
        hits = [row[key]["track"] == row[partner]["track"] == new for row in samples]
        pair = next((i for i in range(1, len(hits)-1) if hits[i] and hits[i+1]), None)
        va.check(pair is not None and edge["first"] == pair and edge["confirmed"] == pair + 1,
                 f"Missing or inconsistent confirmed {key} pair")
        for i in range(pair, len(samples)):
            va.check(samples[i][key]["track"] == new, f"Missing or reverted {key} at sample {i}")
    first_usb = next(i for i, r in enumerate(usb) if r["track"] == new)
    return click, rebuilt["timing"], first_usb


# OBSERVE at 1440x810 CSS pixels, DPR 2. The anchors use device pixels inside
# each crop. Never choose geometry or an anchor by fitting the claimed title.
TITLE_LAYOUT = {"central": (864, 161, 106, 35, 31, 49), "cluster": (316, 161, 118, 29, 24, 41)}
PNG_LIMIT = 256 * 1024
ENCODED_LIMIT = 4 * ((PNG_LIMIT + 2) // 3)


def verify_clip(meter, surface, row):
    clip = row["clip"]
    rect, anchor, text = clip["rect"], clip["anchor"], clip["png"]
    va.check(clip.keys() == {"rect", "anchor", "sha256", "png"}
             and rect.keys() == {"x", "y", "width", "height"}
             and all(type(v) is int for v in (*rect.values(), *anchor))
             and (rect["x"], rect["y"], rect["width"], rect["height"], *anchor) == TITLE_LAYOUT[surface]
             and isinstance(text, str) and 0 < len(text) <= ENCODED_LIMIT, "Invalid title clip bounds")
    raw = base64.b64decode(text, validate=True)
    key = sha256(raw).hexdigest()
    size = 2 * rect["width"], 2 * rect["height"]
    trailer = bytes.fromhex("0000000049454e44ae426082")
    va.check(len(raw) <= PNG_LIMIT and base64.b64encode(raw).decode("ascii") == text
             and key == clip["sha256"] and raw.endswith(trailer) and raw.count(trailer) == 1
             and raw[16:24] == b"".join(v.to_bytes(4, "big") for v in size)
             and raw[24:29] == bytes((8, 2, 0, 0, 0)), "Invalid PNG encoding or fingerprint")
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
        va.check(image.size == size and image.mode == "RGB" and image.n_frames == 1, "Invalid title PNG")
        image.verify()
    detail = {}
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
        track = meter.glyph(surface, image, detail, anchor=anchor)
    va.check(track == row["track"] and (row.get("unmatched") == detail if track is None
             else "unmatched" not in row), "Inconsistent optical observation")
    return key


def scan_grid(data, meter, first, stop):
    """Recheck every retained pair in acquisition order, including unknowns and the negative list."""
    sampled = data["samples"]
    rows = sampled[:1] + ([data["list"]] if "list" in data else []) + sampled[1:]
    retain = data.get("retain_title_clips", False)
    va.check(type(retain) is bool and (not retain or data["resolution"] == "1440x810@2")
             and len(rows) <= 3 + meter.WINDOW_US // 65_000
             and (bool(sampled) if "list" in data else len(sampled) <= 1), "Invalid capture profile or grid")
    counts = {k: Counter() for k in TITLE_LAYOUT}
    fingerprints = {k: set() for k in TITLE_LAYOUT}
    prior = first
    for i, row in enumerate(rows):
        va.check(row.keys() == {"central_dom", "a1", "central_pixels", "cluster_pixels"}
                 and "clip" not in row["a1"]
                 and all(type(t) is int for t in row["a1"]["us"])
                 and row["a1"]["us"] == row["central_dom"]["us"], f"Missing or unpaired scan {i}")
        for key in ("central_dom", "central_pixels", "cluster_pixels"):
            part = row[key]
            begin, end = part["us"]
            va.check(type(begin) is type(end) is int and prior <= begin < end <= stop
                     and (part["track"] is None or type(part["track"]) is int
                          and part["track"] in (meter.OLD, meter.NEW)), f"Invalid {key} scan {i}")
            prior = end
            expected = retain and key.endswith("_pixels")
            va.check(("clip" in part) == expected, f"Unexpected clip grid at scan {i}")
            if expected:
                surface = key.removesuffix("_pixels")
                try:
                    fingerprints[surface].add(verify_clip(meter, surface, part))
                except (KeyError, TypeError, ValueError, OSError, AttributeError, IndexError, EOFError,
                        OverflowError, SyntaxError, ZlibError, Image.DecompressionBombError):
                    raise ValueError(f"Invalid {surface} title clip at scan {i}") from None
                counts[surface][str(part["track"]) if part["track"] else "unknown"] += 1
    summary = dict(mode="retained_png" if retain else "reported_labels_only", verified=bool(retain and rows),
                   checked_images=2*len(rows) if retain else 0, scans=len(rows))
    if retain:
        summary["surfaces"] = {k: dict(tracks=counts[k], distinct_images=len(fingerprints[k]))
                               for k in TITLE_LAYOUT}
    return rows, summary


def click_audit(root, trace, report, path):
    """Join all browser observations to real publications without consulting the current viewer."""
    # Import the probe's pure classifiers only in this mode. No live entry point is called.
    if __package__:
        from . import central_measure as meter
    else:
        import central_measure as meter

    def unique_fields(items):
        obj = dict(items)
        va.check(len(obj) == len(items), "Duplicate central report field")
        return obj

    limit = retention.CHUNK + 2 * (3 + meter.WINDOW_US // 65_000) * ENCODED_LIMIT
    with retention.reader(path) as stream:
        va.check(stream.seek(0, 2) <= limit, "Oversized central report")
        stream.seek(0)
        raw = stream.read(limit + 1)
    data = json.loads(raw, object_pairs_hook=unique_fields)
    va.check(len(raw) <= (limit if data.get("retain_title_clips") is True else retention.CHUNK),
             "Oversized central report")
    combined = "vehicle_input" in data or "vehicle_input_error" in data
    if combined:
        # Preserve the reason for an invalid title grid even before the input can be checked.
        report.update(click_result=dict(status="invalid", passed=False),
                      concurrent=dict(status="incomplete", passed=False, issues=["Invalid USB click evidence"]))
    audit_titles(root, trace, report, path, raw, data, meter)
    if combined:
        paired_command(root, trace, report, data, meter)


def audit_titles(root, trace, report, path, raw, data, meter):
    instance, origin = report["session"]["instance"], report["origin_us"]
    browser = proof.load(root / "browser.json")
    first = max(origin, browser["started_us"])
    stop = min(origin + report["end_us"], browser["stopped_us"])
    va.check(data["clock"] == report["clock"] and data["run"] == root.name
             and data["instance"] == instance and instance and first < stop, "Foreign report or clock")
    # L113's only measured click was calibration. Renaming or relabelling it cannot promote it.
    calibration = (root.name == "L113" or data["status"] == "calibration_only"
                   or path.name == "calibration.json")
    report.update(report_sha256=sha256(raw).hexdigest(), calibration_only=calibration,
                  scope="USB title and viewer samples only. No K28, UART, PCM or physical display verdict.",
                  age_basis="Each sampled token must be fresh from its original GPU latch.",
                  roi_xyxy_exclusive={k: media_proof.PARTS[k] for k in ("title", "time")})
    rows, report["title_clips"] = scan_grid(data, meter, first, stop)
    if data["status"] == "insufficient":
        issue = "Incomplete measurement" if "action_us" in data else "No timed click"
        report.update(status="insufficient", issues=[issue], sample_count=len(data["samples"]),
                      calibration_only=calibration and "action_us" in data)
        return
    va.check(data["stage"] == "evaluate" and not data.get("error")
             and data["status"] in ("calibration_only", "observed"), "Probe did not complete")
    if not calibration:
        va.check(data["actor"] == "Playwright pointer" and data["action"] == "USB Passion paused to Urban"
                 and data["resolution"] == "1440x810@2" and data["profile"] == "HYBRID A1"
                 and data["calibration_fields"] == ["host_start_us", "iframe_performance_us", "host_end_us"]
                 and data["event_fields"] == ["type", "trusted_urban", "iframe_event_us", "iframe_handler_us"],
                 "Unknown probe profile")
    events, planes, groups, pubs = trace[0], trace[5], trace[6], trace[8]

    @lru_cache(maxsize=64)
    def regions(sha):
        image = rgb(va.pixels_for(planes, sha))
        title, clock = (digest(image[y:b, x:r]) for x, y, r, b in report["roi_xyxy_exclusive"].values())
        return meter.RGB.get(title), title, clock

    samples = data["samples"]
    scans, unknown, last_frame = [], [], 0
    for row in [*rows, *data["usb"], *(s for r in rows for s in r.values())]:
        va.check(row.get("instance", instance) == instance and row.get("run", root.name) == root.name,
                 "Mixed run or viewer instance")
    for i, row in enumerate(rows):
        dom, a1 = row["central_dom"], row["a1"]
        if dom["clock_s"] is not None:
            elapsed, remaining = dom["clock_s"]
            duration = meter.playback._TRACKS[dom["track"]-1][1]
            va.check(all(type(t) is int and 0 <= t <= duration for t in (elapsed, remaining))
                     and abs(elapsed + remaining - duration) <= 1, "Invalid player clock")
        if a1["track"] is None:
            va.check(i > 1 and a1.keys() == {"us", "track"}, "Ambiguous or missing baseline A1 token")
            unknown.append(i-1)
            continue
        frame, stamp = a1["frame"], a1["metadata_us"]
        va.check(type(frame) is type(stamp) is int and frame >= last_frame and frame in pubs,
                 f"Unverified or reversed A1 frame at scan {i}")
        pub = pubs[frame]
        sha, latch = pub["sha256"], pub["latch"]
        token = f"HYBRID-A1-{frame}-{stamp}-{sha}"
        track, title, clock = regions(sha)
        va.check(stamp == origin + pub["metadata_us"] and a1["bgrx_sha256"] == sha
                 and a1.get("token", token) == token and pub["dma"]["dma"] == "1350/1350"
                 and origin + pub["published_us"] <= a1["us"][0]
                 and a1["us"][1] < origin + pub["us"] + va.AGE
                 and type(a1["track"]) is int and a1["track"] == track and clock == a1["clock_rgb_sha256"],
                 f"Stale or inconsistent A1 token, title or clock at scan {i}")
        scans.append(dict(sample="list" if i == 1 else max(0, i-1), scan_us=a1["us"], track=track,
                          reconstructed_token=token, title_rgb_sha256=title, clock_rgb_sha256=clock,
                          frame=frame, latch=latch, repeated=frame == last_frame, dma=pub["dma"]["dma"],
                          latch_us=origin + pub["us"], published_us=origin + pub["published_us"]))
        last_frame = frame
    click, timing, usb_index = click_grid(data, meter, first, stop)

    def relative(interval):
        return [interval[0] - click[1], interval[-1] - click[0]]

    usb = data["usb"]
    start = usb[0]["us"][0]
    finish = max(usb[-1]["us"][1], samples[-1]["cluster_pixels"]["us"][1])
    menus = [r for r in history(root, "browser.jsonl") if r["event"] == "click" and r["requested_us"] <= finish]
    va.check(menus and menus[-1]["menu"] == "Audio" and menus[-1]["host_us"] <= start
             and all(r["requested_us"] <= r["host_us"] <= start for r in menus),
             "Missing Audio selection or intervening menu request")
    report.update(click_us=click, scans=scans, unknown_a1_samples=unknown,
                  unique_frames=len({s["frame"] for s in scans}),
                  sampled_latches=len({s["latch"] for s in scans}), browser_edges=timing,
                  first_scan_relative_us={k: relative(samples[v["first"]][k]["us"]) for k, v in timing.items()},
                  unconfirmed_hits={k: [i for i in range(1, v["first"]) if samples[i][k]["track"] == meter.NEW]
                                    for k, v in timing.items()},
                  usb=dict(positions_s=[r["position_s"] for r in usb], first_playing=usb_index,
                           first_read_relative_us=relative(usb[usb_index]["us"]),
                           transition_relative_us=relative([usb[usb_index-1]["us"][0], usb[usb_index]["us"][1]])))
    # Repeated publications from a latch are not independent presentations.
    target = [s for s in scans if s["track"] == meter.NEW and s["sample"] >= timing["a1"]["first"]]
    observed = target[0]
    clocks = [s["central_dom"]["clock_s"] for s in samples[timing["central_dom"]["first"]:]
              if s["central_dom"]["clock_s"] is not None]
    va.check(observed["sample"] == timing["a1"]["first"] and observed["latch_us"] > click[1]
             and len({s["latch"] for s in target}) >= 2 and target[-1]["clock_rgb_sha256"] != observed["clock_rgb_sha256"]
             and len(clocks) >= 2 and clocks[-1][0] > clocks[0][0],
             "Missing post-confirmation latch or clock progression")
    report["first_sampled_a1"] = dict(sample=observed["sample"], frame=observed["frame"], latch=observed["latch"],
                                      latch_relative_us=relative([observed["latch_us"]]),
                                      publication_relative_us=relative([observed["published_us"]]))
    # A sampled frame alone cannot establish that an earlier latch did not show Urban.
    chain = []
    for event in events["gpu.present"]:
        latch = event["latch"]
        if not scans[0]["latch"] <= latch <= scans[-1]["latch"]:
            continue
        block = groups.get(latch)
        image = block[0] if block else {}
        track = regions(image["sha256"])[0] if block else None
        chain.append(dict(latch=latch, track=track, latch_us=origin + event["us"],
                          first_publication=image.get("publication_frame"), bgrx_sha256=image.get("sha256"),
                          dma=image.get("dma", {}).get("dma")))
    report["latches"] = chain
    tracks = [r["track"] for r in chain]
    if (len(chain) != scans[-1]["latch"] - scans[0]["latch"] + 1 or None in tracks
            or tracks != sorted(tracks, reverse=True)):
        report.update(status="insufficient", issues=["Gap, unknown title or reversion in A1 presentations"])
        return
    change = chain[tracks.index(meter.NEW)]
    pub = pubs[change["first_publication"]]
    va.check(click[1] < change["latch_us"] <= observed["latch_us"], "Title already presented before click")
    report["first_inferred_a1"] = dict(**change, latch_relative_us=relative([change["latch_us"]]),
                                       publication_relative_us=relative([origin + pub["published_us"]]))
    report.update(status="CALIBRATION_ONLY" if calibration else "verified_click", passed=not calibration)


SLIDER_CYCLE = ((0, 0), (72, 2200), (118, 3300))
MAX_INPUT_SEPARATION_US = 250_000


def slider_state(seq):
    speed, rpm = SLIDER_CYCLE[seq % len(SLIDER_CYCLE)]
    return dict(seq=seq, speed_kmh=speed, tach_rpm=rpm)


def bind_sliders(root, events, origin, data, click, deadline, ack_budget, out):
    """Bind the independent vehicle instance to the viewer, recorded SPI ACK and KSS command."""
    va.check("vehicle_input_error" not in data, "Viewer reported a slider error")
    item = data.get("vehicle_input")
    va.check(isinstance(item, dict)
             and item.keys() == {"actor", "instance", "before", "target", "after", "dispatch_us", "ack_seen_us"},
             "Missing or incomplete viewer command")
    va.check(item["actor"] == "viewer sliders" and re.fullmatch("[a-f0-9]{32}", item["instance"]),
             "Unknown vehicle actor or instance")
    seq = item["target"]["seq"]
    va.check(type(seq) is int and 0 < seq <= 0xffffffff, "Invalid slider sequence")
    for key, n in (("before", seq-1), ("target", seq), ("after", seq)):
        va.check(item[key] == slider_state(n) and all(type(v) is int for v in item[key].values()),
                 f"Inconsistent slider state: {key}")
    start, finish = item["dispatch_us"]
    seen, confirmed = item["ack_seen_us"]
    va.check(all(type(x) is int for x in (start, finish, seen, confirmed))
             and data["action_us"][1] <= start < finish <= data["calibration"][1][0]
             and data["calibration"][1][2] <= seen < confirmed <= min(deadline, start + ack_budget),
             "Slider dispatch or acknowledgement outside the observation")
    out.update(seq=seq, before=item["before"], target=item["target"], dispatch_us=[start, finish],
               ack_seen_us=[seen, confirmed])
    log = proof.load(root / "vehicle.json")
    va.check(all(e["name"] in ("vehicle.request", "vehicle.spi_ack") and e["instance"] == item["instance"]
                 and type(e["host_us"]) is int for e in log), "Foreign vehicle event")
    for name in ("vehicle.request", "vehicle.spi_ack"):
        recorded = [dict(e, us=e["host_us"] - origin) for e in log if e["name"] == name]
        for event in recorded:
            del event["host_us"]
        va.check(recorded == events[name], "Vehicle log and timeline disagree")
    prefix = [r for r in log if r.get("issued_us", r["host_us"]) <= deadline]
    va.check(len(prefix) == 2*seq, "Missing, duplicate or interfering vehicle command")
    wire = [e for e in events["kss.instruments"] if origin + e["us"] <= deadline]
    first = {}
    for e in wire:
        # KSS seq is a rolling packet count. Only command identifies the viewer request.
        n = e["command"]
        va.check(all(type(e[k]) is int for k in ("command", "speed", "rpm", "us"))
                 and 0 <= n <= seq and (e["speed"], e["rpm"]) == SLIDER_CYCLE[n % len(SLIDER_CYCLE)],
                 "Unexpected KSS payload")
        first.setdefault(n, origin + e["us"])
    va.check(list(first) == list(range(seq+1)) and all(a["command"] <= b["command"]
             and a["us"] < b["us"] for a, b in zip(wire, wire[1:])), "Missing or reversed KSS command")
    prior = first[0]
    for n, (request, ack) in enumerate(zip(prefix[::2], prefix[1::2]), 1):
        state = slider_state(n)
        issued, received, acknowledged = request["issued_us"], request["host_us"], ack["host_us"]
        va.check(request["name"] == "vehicle.request" and ack["name"] == "vehicle.spi_ack"
                 and all("key" not in e and all(type(e[k]) is int and e[k] == v for k, v in state.items())
                         for e in (request, ack))
                 and type(issued) is int and prior < issued <= received <= first[n] <= acknowledged
                 and (n == seq or acknowledged < data["usb"][0]["us"][0]), "Invalid vehicle request or SPI ACK")
        prior = acknowledged
    bounds = [issued - click[1], issued - click[0]]
    out.update(issued_us=issued, request_us=received, kss_us=first[seq], spi_ack_us=acknowledged,
               issued_relative_us=bounds, kss_samples=sum(e["command"] == seq for e in wire),
               issued_to_kss_us=first[seq]-issued, issued_to_spi_ack_us=acknowledged-issued)
    va.check(start < issued and max(map(abs, bounds)) <= MAX_INPUT_SEPARATION_US
             and acknowledged <= confirmed, "Command outside click tolerance or viewer ACK too early")
    out["command_verified"] = True


def visible_latches(events, report, samples, title, out):
    """Keep only captures fully contained in the DMA presentation named by their token."""
    origin = report["origin_us"]
    presentations = events["gpu.present"]
    ends = {a["latch"]: origin + b["us"] for a, b in zip(presentations, presentations[1:])
            if b["latch"] == a["latch"] + 1 and 0 < b["us"] - a["us"] <= va.AGE}
    first = max(edge["first"] for edge in report["browser_edges"].values())
    paired = [s for s in report["scans"] if type(s["sample"]) is int and s["sample"] >= first
              and s["track"] == title and all(c["track"] == title for c in samples[s["sample"]].values())]
    confirmed = next((b["sample"] for a, b in zip(paired, paired[1:]) if b["sample"] == a["sample"] + 1), None)
    va.check(confirmed is not None, "No consecutive four-channel title confirmations")
    cutoff = samples[confirmed]["cluster_pixels"]["us"][1]
    out.update(confirmed_sample=confirmed, confirmed_us=cutoff, paired_samples=len(paired))
    contained = {}
    for scan in paired:
        i, latch = scan["sample"], scan["latch"]
        row = samples[i]
        # A current browser token can still refer to the preceding GPU presentation.
        if (scan["latch_us"] > cutoff and scan["published_us"] <= row["a1"]["us"][0]
                and row["cluster_pixels"]["us"][1] < ends.get(latch, 0)):
            contained.setdefault(latch, []).append(i)
    return contained


def slider_motion(trace, report, samples, title, out):
    """Measure angles from DMA-verified pixels. Arrival at the target is optional."""
    planes, groups = trace[5:7]
    origin = report["origin_us"]
    prior, goal = (proof.angles_for(out[k]["speed_kmh"], out[k]["tach_rpm"]) for k in ("before", "target"))
    sign = {k: 1 if goal[k] > prior[k] else -1 for k in goal}
    tol = proof.TOLERANCE_DEG
    visible = visible_latches(trace[0], report, samples, title, out)

    @lru_cache(maxsize=32)
    def angles(sha):
        data = va.pixels_for(planes, sha)
        readings = dials.read(data)
        va.check(all(readings[k] and readings[k]["bands"] >= 9 and
                     type(readings[k]["reading"]) in (int, float) for k in goal),
                 "Unreadable Classic needle")
        return {k: readings[k]["angle"] for k in goal}

    points = out["latches"] = []
    for row in report["latches"]:
        latch = row["latch"]
        pub = groups[latch][0]
        t = row["latch_us"]
        va.check(pub["sha256"] == row["bgrx_sha256"] and origin + pub["us"] == t
                 and pub["dma"]["dma"] == "1350/1350" and (not points or
                 latch == points[-1]["latch"] + 1 and 0 < t - points[-1]["latch_us"] <= va.AGE),
                 "Unverified or interrupted A1 needle sequence")
        angle = angles(pub["sha256"])
        points.append(dict(latch=latch, latch_us=t, frame=pub["latch_frame"],
                           published_us=origin + pub["published_us"], angle_deg=angle,
                           track=row["track"], paired_title=latch in visible,
                           contained_samples=visible.get(latch, [])))
        va.check(all(min(prior[k], goal[k])-tol <= angle[k] <= max(prior[k], goal[k])+tol
                     and (t >= out["kss_us"] or abs(angle[k]-prior[k]) <= tol)
                     and (len(points) == 1 or sign[k]*(angle[k]-points[-2]["angle_deg"][k]) >= -tol)
                     for k in goal), "Premature, reversed or off-course needle motion")
    baseline = [r for r in points if r["published_us"] < out["issued_us"]]
    after = [r for r in points if r["latch_us"] > out["spi_ack_us"]]
    shared = [r for r in after if r["paired_title"] and r["track"] == title]
    va.check(len(baseline) >= 2 and out["issued_us"] - baseline[-1]["latch_us"] <= va.AGE,
             "No stable pre-command A1 baseline")

    def span(rows):
        if not rows:
            return dict(latches=0, both_moved=False)
        delta = {k: round(rows[-1]["angle_deg"][k] - rows[0]["angle_deg"][k], 3) for k in goal}
        return dict(first=rows[0]["latch"], last=rows[-1]["latch"], latches=len(rows),
                    delta_deg=delta, both_moved=all(sign[k]*delta[k] > 2*tol for k in goal))

    # Both hands must move in the same step. Never bridge a missing or stale capture.
    runs = []
    for left, right in zip(shared, shared[1:]):
        if right["latch"] == left["latch"] + 1 and span((left, right))["both_moved"]:
            if not runs or runs[-1][-1] is not left:
                runs.append([left])
            runs[-1].append(right)
    out.update(post_ack=span(after), on_urban=span(max(runs, key=len, default=[])),
               motion_spans=[span(rows) for rows in runs], tolerance_deg=tol,
               first_motion_us={k: next((row["latch_us"] for row in after
                                if sign[k]*(row["angle_deg"][k]-prior[k]) > 2*tol), None) for k in goal},
               target_seen=any(all(abs(row["angle_deg"][k]-goal[k]) <= tol for k in goal) for row in after))
    va.check(out["on_urban"]["both_moved"], "No confirmed motion of both needles while Urban was visible")


def paired_command(root, trace, report, data, meter):
    """Keep title evidence when the independently requested vehicle command is incomplete."""
    report["scope"] = "One USB click and slider command. No physical input, final scale or K28 verdict."
    report["click_result"] = dict(status=report["status"], passed=report["passed"])
    out = report["concurrent"] = dict(status="incomplete", passed=False, command_verified=False,
                                      max_separation_us=MAX_INPUT_SEPARATION_US, issues=[])
    try:
        va.check(report["passed"], "The USB click was not independently verified")
        va.check(report["title_clips"]["verified"], "Missing retained title PNGs")
        click = report["click_us"]
        deadline = min(report["origin_us"] + report["end_us"], click[0] + meter.WINDOW_US)
        bind_sliders(root, trace[0], report["origin_us"], data, click, deadline, meter.SLIDER_ACK_US, out)
        slider_motion(trace, report, data["samples"], meter.NEW, out)
        out.update(status="verified", passed=True)
    except (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, AttributeError, RuntimeError,
            ZlibError) as exc:
        out["issues"].append(f"{type(exc).__name__}: {exc}")
    if not report["calibration_only"]:
        report.update(status="verified_concurrent" if out["passed"] else "insufficient", passed=out["passed"])


def analyze(root, required=(), viewer=None, *, central_report=None):
    if len(root.parts) == 1 and re.fullmatch(r"L\d{3,5}", root.name):
        root = transition.RUNS / root
    report = dict(run=root.name, status="invalid", passed=False, issues=[], clock="CLOCK_MONOTONIC",
                  roi_xyxy_exclusive=media_proof.BODY, age_limit_us=va.AGE,
                  age_basis="First publication per latch. Controls use their own publication.",
                  scope="Player body and needle motion only. No credit for M14, scale accuracy or central timing.")
    try:
        va.check(len(set(required)) == len(required), "Repeated control")
        retention.check_run(root)
        before = transition.snapshot(root)
        trace = media_proof.recording(root, report)
        if central_report is not None:
            va.check(not required and not viewer, "Separate --central from the control and viewer audits")
            click_audit(root, trace, report, central_report)
            va.check(before == transition.snapshot(root), "Recording changed during analysis")
            return report
        measured = measure(root, trace, report)
        report["holds"] = held_spans(measured[0])
        report["motion"] = motions(trace[0], measured[0], report["origin_us"], report["end_us"])
        report["central"] = central(root, trace, measured[0], report["origin_us"], viewer)
        checked = controls(root, required, trace, measured, report["origin_us"])
        va.check(before == transition.snapshot(root), "Recording changed during analysis")
        passed = any(m["dynamic"] for m in report["motion"]) and all(c["status"] == "verified" for c in checked.values())
        report.update(status="dynamic_a1" if passed else "insufficient", passed=passed, controls=checked)
    except (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            RuntimeError, ZlibError, Image.DecompressionBombError, ImportError) as exc:
        report.update(status="invalid", passed=False)
        report["issues"].append(f"{type(exc).__name__}: {exc}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--require", nargs="+", default=[], metavar="CONTROL")
    parser.add_argument("--viewer", nargs=2, metavar=("PNG", "SCAN"),
                        help="Annotate a manually read viewer scan. Does not affect pixel acceptance.")
    parser.add_argument("--central", type=Path, metavar="REPORT",
                        help="Independently audit the saved central_measure.py click and A1 timing")
    args = parser.parse_args()
    if args.central and (args.require or args.viewer):
        parser.error("--central is a separate audit")
    result = analyze(args.directory, args.require, args.viewer, central_report=args.central)
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(2 if result["status"] == "invalid" else int(not result["passed"]))
