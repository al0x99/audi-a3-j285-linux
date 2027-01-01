"""Verify BrowserFpk player pixels on a closed SW0088 A1 recording, offline.

The fixed bilinear model was estimated on the USB icon and progress bar of
L083's Passion sample. It is not a GPU specification. Scores describe the
player body, excluding the differently composed heading. Track labels require
visual inspection of the named controls. This does not measure sound or prove
which upload of repeated bytes the GPU consumed. K28 verdicts are unchanged.

Run with a directory or a Linux run ID. --require accepts control file stems.
Times are host CLOCK_MONOTONIC microseconds relative to origin_us. Exit codes
are 0 for two different title regions with multiple clock readings, crossed
controls and all required samples, 1 for insufficient evidence, 2 for invalid
input. JSON goes to stdout only.
"""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re

import numpy as np
from PIL import Image

if __package__:
    from . import proof, retention, sync, transition, video_audit as va
else:
    import proof, retention, sync, transition, video_audit as va


# Half-open (left, top, right, bottom) in the 1920 x 720 visible raster.
BODY = (691, 206, 1230, 590)
PARTS = {"title": (725, 240, 1110, 302), "time": (970, 508, 1182, 558),
         "progress": (726, 560, 1195, 579)}
TOLERANCE = 1
PLAYER = "MEDIA_FPK_PLAYER_*"
RADIO_PLAYER = "RADIO_FPK_PLAYER"


def body(raw, project=False):
    """Keep the one-pixel source halo. BGRX padding is never a color channel."""
    x, y, right, bottom = BODY
    rgb = np.frombuffer(raw, np.uint8).reshape(720, 1920, 4)[:, :, 2::-1]
    if not project:
        return rgb[y:bottom, x:right].astype(np.int16)
    a = rgb[y:bottom + 1, x - 1:right].astype(np.float64)
    u = np.arange(x, right)[None, :, None] / 6000
    v = np.arange(y, bottom)[:, None, None] / 6150
    horizontal = (1 - u) * a[:, 1:] + u * a[:, :-1]
    return np.rint((1 - v) * horizontal[:-1] + v * horizontal[1:]).astype(np.int16)


def part(a, name):
    x, y, right, bottom = PARTS[name]
    return a[y - BODY[1]:bottom - BODY[1], x - BODY[0]:right - BODY[0]]


def mismatches(a, b):
    counts = {}
    for key in PARTS:
        changed = np.abs(part(a, key) - part(b, key)) > TOLERANCE
        counts[key] = int(np.count_nonzero(changed[:, :, 0] | changed[:, :, 1] | changed[:, :, 2]))
    return counts


def score(predicted, actual, previous, bc, alternatives):
    """Never use the image score to select a source, screen, latch or timestamp."""
    active = ((predicted != 0) | (actual != 0)).any(axis=2)
    error = np.abs(predicted - actual)
    parts = {k: dict(active=int(part(active, k).sum()), maximum=int(part(error, k).max()),
                     contrast=int(min(np.ptp(part(a, k)) for a in (predicted, actual))))
             for k in PARTS}
    negatives = dict(previous=mismatches(predicted, previous), bc=mismatches(predicted, bc))
    for sign in (-1, 1):
        for axis, key in enumerate(("y", "x")):
            negatives[f"{key}{sign:+d}"] = mismatches(np.roll(predicted, sign, axis), actual)
    scores = {digest: sum(mismatches(other, actual).values()) for digest, other in alternatives}
    closest = min(scores, key=scores.get) if scores else None
    passed = (error.max() <= TOLERANCE and all(row["contrast"] > TOLERANCE for row in parts.values())
              and all(sum(v.values()) for v in negatives.values()) and closest and scores[closest] > 0)
    return dict(passed=bool(passed), body_active=int(active.sum()), maximum=int(error.max()),
                regions=parts, negatives=negatives, other_csi=len(scores), closest_sha256=closest,
                closest_errors=scores.get(closest))


def recording(root, report, *, isolate=False):
    """Replay the full trace. Optional diagnostics flag gaps without certifying the run."""
    def load(name):
        return proof.load(root / (name + ".json"))

    options, experiment = load("run")["options"], load("experiment")
    va.check(root.name == options["name"] == experiment["args"]["name"]
             and options["csi_input"] == "live" and options["csi_bgrx"] == options["csi_video"] == "True",
             "Expected live BrowserFpk video in this run")
    origin, kind, trace = proof.recorded_events(root)
    end, = (r["us"] for r in trace if r["name"] == "observation.end")
    with retention.reader(root / "lifecycle.trace") as stream:
        stream.seek(-128, 2)
        finish = int(stream.read().splitlines()[-1].split()[1])
    va.check(kind == "lifecycle" and 0 < end <= finish - origin, "Unclosed lifecycle")
    events = va.index_events(trace, load("totals"), end)
    va.corroborate(root, events, origin, end)
    cap, comp, render = load("capture"), load("composite"), load("rendering")
    va.check(cap["complete"] is render["complete"] is True
             and all(r["clock"] == "CLOCK_MONOTONIC" for r in (cap, comp, render)), "Incomplete recording")
    offers, archive, rec = load("cluster-source"), root / "cluster-bands.rgbx.gz", load("csi-recording")
    va.check(va.verify_bands(archive, offers) == rec["bands"] and rec["verified"] is True
             and archive.stat().st_size == rec["band_bytes"], "Missing or inconsistent annotation data")
    window = [r for r in offers if r["sent_us"] <= origin + end]
    if isolate:
        # A stale offer is separable only when the hardware never consumed it.
        # Keep every DMA and decoder event in replay, including unlogged POSTs.
        va.ordered(window, "frame")
        va.check(all(a["sent_us"] < b["sent_us"] and a["host_us"] <= b["host_us"]
                     for a, b in zip(window, window[1:])), "Unordered offer times")
        stale = [r for r in window if r["sent_us"] - r["host_us"] > va.AGE]
        skipped = {r["frame"] for r in stale}
        va.check(skipped.isdisjoint(e["seq"] for e in events["csi.dma"]), "Stale offer reached DMA")
        report["isolated"] = dict(stale_unconsumed=[
            dict(seq=r["frame"], capture=r.get("video_capture"), age_us=r["sent_us"] - r["host_us"],
                 sent_us=r["sent_us"] - origin) for r in stale])
        window = [r for r in window if r["frame"] not in skipped]
    source, _ = va.sources(root, window, "live", True)
    records = va.ordered(cap["records"], "n")
    dma, pairs, wrappers, rejected, pending = va.replay(
        (e for e in trace if 0 <= e["us"] <= end), source, records, origin)
    del trace
    paired = va.ordered((r for r in records.values() if r.get("bands_valid")), "seq")
    va.check(pairs <= paired.keys() and len(pairs) + len(rejected) == len(events["ipu.frame"])
             and len(dma) == cap["verified_dma"], "Incomplete queue replay")
    report.update(origin_us=origin, end_us=end, git=experiment.get("git"),
                  reported=dict(k28_composite=comp["passed"], k28_capture=cap["passed"],
                                k28_rendering=render["passed"]),
                  transport=dict(bands=len(offers), dma=len(dma), decoded=len(pairs), wrappers=len(wrappers),
                                 rejected_dequeues=rejected, open_dequeue=bool(pending)))
    rasters = {}
    for suffix in va.RASTER_SUFFIXES:
        for path in sorted(root.glob(f"csi-*{suffix}")):
            va.index_raster(path, rasters, report["issues"])
    refs = {n for n, s in source.items() if s.get("video_id")}
    va.check(all(source[n]["video_sha256"] in rasters and
                 rasters[source[n]["video_sha256"]][1] == source[n]["video_crc32"] for n in refs),
             "CSI pixels do not match the offered SHA-256 and CRC32")
    rows, status = sync.read_rows(root / "browser.jsonl")
    posts = [r for r in rows if r["event"] == "video" and r["status"] == 204 and r["size"] == va.RASTER]
    captures = {s["video_capture"]: s for s in source.values() if s.get("video_id")}
    missing = captures.keys() - va.matched_captures(captures, posts)
    va.check(status == "ok" and (isolate or not missing), "A full-size BrowserFpk POST is missing")
    if isolate:
        report["isolated"]["missing_post_captures"] = sorted(missing)
        report["reported"]["failures"] = dict(capture=cap.get("failures"), composite=comp.get("failures"),
                                                rendering=render.get("failures"))
    bound = {n: r for n, r in source.items() if r.get("video_capture") not in missing}
    va.check(bound, "No attributable BrowserFpk source")
    va.bind_session(root, load, bound, report, (options, experiment["args"], cap, comp, render,
                    *records.values()), refs & bound.keys())
    va.check(report["session"]["bound"] and not report["issues"]
             and all(r.get("run", root.name) == root.name and r["instance"] == report["session"]["instance"]
                     for r in offers if r["sent_us"] <= origin + end), "Unbound BrowserFpk or invalid raster")

    excluded = Counter()
    pubs = proof.publications(root, events, origin, end, excluded)
    published = va.ordered(load("published"), "frame")
    planes = {}
    for suffix in va.RASTER_SUFFIXES:
        for path in sorted(root.glob(f"live-*{suffix}")):
            frame = int(path.name.split("-")[1].split(".")[0])
            va.index_raster(path, planes, report["issues"], published[frame]["sha256"])
    va.check(not report["issues"], "Invalid A1 archive")
    groups = defaultdict(list)
    gpu = {(r["tick"], r["frame"]): r for r in events["gpu.proof"]}
    for row in pubs.values():
        sha, latch = row["sha256"], row["latch"]
        va.check(sha in planes and planes[sha][1] == row["crc32"], "Missing or inconsistent A1 raster")
        va.check(not groups[latch] or groups[latch][0]["sha256"] == sha, "Conflicting A1 publications")
        proof_row = gpu[row["tick"], row["latch_frame"]]
        row["dma"] = {k: proof_row[k] for k in ("dma", "ggtt", "target", "scan", "pending", "resets")}
        groups[latch].append(row)
    report.update(verified_latches=len(groups), verified_publications=len(pubs), distinct_csi=len(rasters),
                  rejected_publications=dict(excluded))
    return events, source, paired, wrappers, rasters, planes, groups, published, pubs


def ownership(events, source, paired, wrappers, groups, origin, *, player=PLAYER):
    """Choose the last completed texture before swap, independently of RGB."""
    va.check(player in (PLAYER, RADIO_PLAYER), "Unsupported player screen")
    timeline = {}

    def last(key, stamp):
        if key not in timeline:
            timeline[key] = [r["us"] for r in events[key]]
        i = bisect_right(timeline[key], stamp)
        return events[key][i - 1] if i else {}

    for side in ("MMI", "J285"):
        prefix = side + " UART sampled"
        events[side] = sorted((r for name in events if name.startswith(prefix)
                               for r in events[name]), key=lambda r: r["us"])
    by_time = {t: n for n, t in wrappers.items()}
    va.check(len(by_time) == len(wrappers), "Ambiguous texture completion")
    dma = va.ordered(events["csi.dma"], "seq")
    gates = va.ordered(events["media.visibility.gates"], "n")
    owners = {}
    publications = [r for rows in groups.values() for r in rows]
    publication_times = [r["published_us"] for r in publications]
    for latch, rows in groups.items():
        t = rows[0]["us"]
        context = last("cluster.context", t)
        visibility = last("media.visibility.result", t)
        request = last("sync.display", t)
        if request.get("rsi") != 32 or context.get("rsi") != 32 or visibility.get("rcx") != 1:
            continue
        start = request["us"]
        i = bisect_right(publication_times, start - 1)
        if not i:
            continue
        bc = publications[i - 1]
        gate = gates[visibility["n"]]
        uart = {s: last(s, t) for s in ("MMI", "J285")}
        if (not 0 < start - bc["us"] <= va.AGE or last("cluster.context", bc["us"]).get("rsi") != 177
                or last("media.visibility.result", bc["us"]).get("rcx") != 0
                or min(context["us"], gate["us"]) < start
                or tuple(gate[k] for k in ("rdi", "rsi", "rdx", "rax")) != (4, 4, 1, 1)
                or any(r.get("us", -1) < start or not re.fullmatch(side + va.UART, r["name"])
                       for side, r in uart.items())):
            continue
        swap, esel, render = (last(k, t) for k in ("swap.result", "esel.swap.result", "render.result"))
        if (not all((swap, esel, render)) or not swap["n"] == esel["n"] == render["n"]
                or (swap["rax"], esel["rax"], render["rax"]) != (1, 1, 0)
                or not swap["us"] <= esel["us"] <= render["us"] < t):
            continue
        texture = last("lvds.texture.result", swap["us"])
        result = last("video.result", swap["us"])
        seq = by_time.get(texture.get("us"))
        if (seq is None or result.get("n") != texture["n"] or result["rax"] != 1
                or not texture["us"] <= result["us"] < swap["us"]):
            continue
        s, r = source[seq], paired[seq]
        if not r.get("fresh") or s.get("video_screen") != player:
            continue
        capture = s["video_host_us"] - origin
        if (capture < max(start, last("csi.start", t)["us"]) or t - r["dma_us"] > va.AGE
                or not capture <= s["host_us"] - origin <= s["sent_us"] - origin <= r["dma_us"]
                or not r["dma_us"] <= r["us"] <= r["last_us"] <= r["wrapper_us"] < swap["us"]):
            continue
        previous = last("swap.result", groups[latch - 1][0]["us"]) if latch - 1 in groups else {}
        owners[latch] = dict(request_us=start, bc=bc, context_us=context["us"],
                             visibility_us=visibility["us"], uart_us={k: v["us"] for k, v in uart.items()},
                             capture=s["video_capture"], capture_us=capture, video_id=s["video_id"],
                             source_sha256=s["video_sha256"], source_crc32=s["video_crc32"], seq=seq,
                             band_sha256=s["sha256"], band_crc32=s["crc32"], band_dma_crc32=dma[seq]["dma_crc"],
                             dm=s["dm_counter"], hmi=s["hmi_counter"], ipu_frame=r["n"], ipu_us=r["us"],
                             dma_frame=dma[seq]["frame"], dma_bytes=dma[seq]["bytes"], cookie=r["cookie"],
                             raster_us=r["raster_us"], upload_us=r["upload_us"], upload_return_us=r["upload_return_us"],
                             dma_us=r["dma_us"], wrapper_us=texture["us"], video_result_us=result["us"],
                             previous_swap_us=previous.get("us"), swap_us=swap["us"],
                             esel_swap_us=esel["us"], render_us=render["us"])
    return owners


def transitions(groups, owners, planes, rasters):
    """Require adjacent verified latches. Later repeats cannot rescue a missing edge."""
    @lru_cache(maxsize=8)
    def plane(digest):
        return body(va.pixels_for(planes, digest))

    projected = {digest: body(va.pixels_for(rasters, digest), True) for digest in rasters}
    measured, held = [], {}
    for latch, owner in owners.items():
        if latch - 1 not in groups:
            continue
        row, prev = groups[latch][0], groups[latch - 1][-1]
        sha = owner["source_sha256"]
        if row["sha256"] == prev["sha256"]:
            prior = held.get(latch - 1)
            if (prior and prior["source"]["capture"] == owner["capture"]
                    and prior["source"]["request_us"] == owner["request_us"]
                    and prior["source"]["source_sha256"] == sha):
                held[latch] = prior
            continue
        if (not 0 < row["published_us"] - owner["capture_us"] <= va.AGE
                or owner["previous_swap_us"] is None or owner["wrapper_us"] <= owner["previous_swap_us"]):
            continue
        bc = owner["bc"]
        expected = projected[sha]
        pixels = score(expected, plane(row["sha256"]), plane(prev["sha256"]), plane(bc["sha256"]),
                       ((k, v) for k, v in projected.items() if k != sha))
        hashes = {k: sha256(part(expected, k).astype(np.uint8).tobytes()).hexdigest() for k in PARTS}
        item = dict(source=owner, csi_file=rasters[sha][0].name, a1_file=planes[row["sha256"]][0].name,
                    previous=prev, first=row, pixels=pixels, projected_rgb_sha256=hashes,
                    capture_to_latch_us=row["us"] - owner["capture_us"],
                    capture_to_publication_us=row["published_us"] - owner["capture_us"])
        measured.append(item)
        if pixels["passed"]:
            held[latch] = item
    return measured, held, projected


def confirmed_audio(sample, stamp, history, times):
    """Bind the snapshot to the last change observed by BenchLink at that time."""
    if not (isinstance(sample, dict) and sync.valid_sample(sample) and sample["ready"]
            and sync.unsigned(sample.get("host_us")) and abs(sample["host_us"] - stamp) <= va.AGE
            and all(sample[s]["ack"] and sample[s]["sync"] for s in sync.SIDES)
            and sync.paired_context(sample) == 32):
        return False
    index = bisect_right(times, sample["host_us"]) - 1
    if index < 0:
        return False
    previous = history[index]
    return (0 <= sample["host_us"] - previous["host_us"] < sync.STATUS_US
            and all(previous[k] == sample[k] for k in ("ready", *sync.SIDES)))


def controls(root, origin, owners, held, planes, published, pubs):
    """Names are references for human inspection only. A PNG never supplies A1 bytes."""
    output = {}
    history, status = sync.read_rows(root / "fpk-samples.jsonl", samples=True)
    va.check(status == "ok", f"Missing or invalid FPK history: {status}")
    times = [r["host_us"] for r in history]
    seen = set()
    vehicle_ids = {r["instance"] for r in proof.load(root / "vehicle.json") if r.get("instance")}
    menus, _ = sync.read_rows(root / "menus.jsonl")
    for r in menus:
        vehicle = (r.get("last") or {}).get("vehicle")
        if vehicle and vehicle.get("instance"):
            vehicle_ids.add(vehicle["instance"])
    for path in sorted((root / "controls").glob("*.json")):
        record = proof.load(path)
        if "meta" not in record:
            continue
        meta = record["meta"]
        frame, sha = meta["frame"], meta["sha256"]
        if record.get("input"):
            vehicle_ids.add(record["input"]["instance"])
        va.check(len(vehicle_ids) <= 1, "Conflicting vehicle instances")
        va.check(meta.items() <= published[frame].items() and meta["category"] == "HYBRID"
                 and meta["plane"] == "A1" and sha in planes, f"Invalid control metadata: {path.name}")
        raw = va.pixels_for(planes, sha)
        with Image.open(path.with_suffix(".png"), formats=["PNG"]) as image:
            va.check(image.size == (1920, 720) and image.mode == "RGB"
                     and image.tobytes() == Image.frombytes("RGB", image.size, raw, "raw", "BGRX").tobytes(),
                     f"Control differs from A1: {path.name}")
        entry = output[path.stem] = dict(frame=frame, sha256=sha, status="excluded_publication")
        if frame not in pubs:
            continue
        row = pubs[frame]
        entry.update(a1=row, status="no_verified_player_transition")
        latch = row["latch"]
        if latch not in held:
            continue
        owner, item = owners[latch], held[latch]
        fpk = record.get("fpk", {})
        va.check(frame not in seen, f"Reused player publication: {frame}")
        seen.add(frame)
        sample_ok = confirmed_audio(fpk, origin + row["metadata_us"], history, times)
        entry.update(status="verified" if sample_ok else "unconfirmed_fpk", source=owner,
                     first_latch=item["first"]["latch"], title_rgb_sha256=item["projected_rgb_sha256"]["title"],
                     fpk_ready=fpk.get("ready"), vehicle_instance=record.get("input", {}).get("instance"),
                     capture_age_us=row["published_us"] - owner["capture_us"],
                     held_latches=latch - item["first"]["latch"])
    return output


def cross_checks(checked, planes, projected):
    """Compare every named player control with controls showing a different title."""
    verified = {k: v for k, v in checked.items() if v["status"] == "verified"}
    for key, row in verified.items():
        actual = body(va.pixels_for(planes, row["sha256"]))
        row["swapped"] = {other: mismatches(projected[v["source"]["source_sha256"]], actual)
                          for other, v in verified.items() if v["title_rgb_sha256"] != row["title_rgb_sha256"]}
        va.check(all(diff["title"] > 0 for diff in row["swapped"].values()), f"Ambiguous title: {key}")


def analyze(root, required=()):
    required = tuple(required)
    root = Path(root)
    if len(root.parts) == 1 and re.fullmatch(r"L\d{3,5}", root.name):
        root = transition.RUNS / root
    report = dict(run=root.name, status="invalid", passed=False, clock="CLOCK_MONOTONIC",
                  model=dict(body=BODY, regions=PARTS, sample="(x-x/6000, y+y/6150)", tolerance=TOLERANCE,
                             calibrated_on="L083 Passion USB icon and progress bar"),
                  scope="Player pixels only. No OCR, sound, playback state or K28 reclassification.",
                  required=list(required), issues=[])
    try:
        retention.check_run(root)
        before = transition.snapshot(root)
        events, source, paired, wrappers, rasters, planes, groups, published, pubs = recording(root, report)
        owners = ownership(events, source, paired, wrappers, groups, report["origin_us"])
        changes, held, projected = transitions(groups, owners, planes, rasters)
        checked = controls(root, report["origin_us"], owners, held, planes, published, pubs)
        cross_checks(checked, planes, projected)
        va.check(before == transition.snapshot(root), "Recording changed during analysis")
        matches = [r for r in changes if r["pixels"]["passed"]]
        titles = defaultdict(list)
        for r in matches:
            titles[r["projected_rgb_sha256"]["title"]].append(r)
        summary = {}
        for title, rows in titles.items():
            summary[title] = dict(transitions=len(rows),
                                  time_regions=len({r["projected_rgb_sha256"]["time"] for r in rows}),
                                  progress_regions=len({r["projected_rgb_sha256"]["progress"] for r in rows}))
        missing = [k for k in required if checked.get(k, {}).get("status") != "verified"]
        # A third, unrelated capture cannot supply a missing negative control.
        selected = set(required) if required else set(checked)
        crossed = {row["title_rgb_sha256"] for name, row in checked.items()
                   if name in selected and selected.intersection(row.get("swapped", ()))}
        passed = not missing and sum(summary[k]["time_regions"] > 1 for k in crossed) >= 2
        report.update(status="verified" if passed else "insufficient", passed=passed, controls=checked,
                      transitions=changes, verified_transitions=len(matches), title_regions=summary,
                      unconfirmed_required=missing, compared_titles=len(crossed))
    except (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            RuntimeError, va.ZlibError) as exc:
        report["issues"].append(f"{type(exc).__name__}: {exc}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--require", nargs="+", default=[], metavar="CONTROL",
                        help="Require every named control and compare titles only within this set")
    args = parser.parse_args()
    result = analyze(args.directory, args.require)
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(2 if result["status"] == "invalid" else int(not result["passed"]))
