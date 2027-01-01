"""Verify changing player textures on the original emulated A1 plane, offline.

    lab/projection_proof.py L096 --latches 1054 1087 1142 --out /tmp/verified-radio
    lab/projection_proof.py L083 --latches 533 555
    lab/projection_proof.py L951 --projection video --out /tmp/verified-video
    lab/projection_proof.py L8524 --projection all --movie-source /path/to/strada.mkv
    lab/projection_proof.py /path/to/L953 --projection all --diagnose --out /tmp/partial-video
    lab/projection_proof.py L096 --pixels-only 14 12543 --pixels-only 15 13233

The normal path chooses sources by trace order, never by pixel score. Exit 0
requires two distinct, discriminating changes and no failed candidate. Exit 1
means insufficient evidence (including explicit pixel-only comparisons).
Exit 2 means invalid input or failed export. --diagnose always gives a nonzero
exit, preserving gaps and original verdicts. No changes are made to the run.
A3_PROOF_PIXEL_WORKERS=1..8 selects offline pixel workers (default 1).
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import csv
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
from statistics import median
import subprocess
import tempfile
import zlib

import numpy as np
from PIL import Image

if __package__:
    from . import capture, dials, media_proof as mp, retention, sampling as s, transition, video_audit as va
else:
    import capture
    import dials
    import media_proof as mp
    import retention
    import sampling as s
    import transition
    import video_audit as va


TAG = re.compile(r"(video|navigation|phone):([0-9]+):([0-9]+)")
SIZE = (s.WIDTH, s.HEIGHT)
CENTRE = np.s_[:, 21:-22]
INSET = np.s_[18:354, 21:-22]
FILM = np.s_[52:331, 21:517]


def movie_records(path, fields, kind=None):
    with path.open(newline="") as stream:
        rows = csv.DictReader(stream, strict=True)
        va.check(rows.fieldnames == fields.split(","), f"Invalid {path.name} header")
        for row in rows:
            if kind is not None and row.pop("kind") != kind:
                continue
            va.check(None not in row and all(v and v.isascii() and v.isdecimal() for v in row.values()),
                     f"Malformed {path.name} row {rows.line_num}")
            yield {k: int(v) for k, v in row.items()}


def replay_samples(clip, samples):
    """Replay sequentially, including unsampled frames and loops. Never search for a pixel match."""
    if __package__:
        from .live import hub
        from .live.feed import Pair
        from .phone.movie import FPS, encode_pair
    else:
        from live import hub
        from live.feed import Pair
        from phone.movie import FPS, encode_pair
    raster = np.zeros((s.HEIGHT, s.WIDTH, 4), dtype=np.uint8)
    with ExitStack() as stack:
        reader = hub.Movie(stack, clip, FPS, audio=False, frames=None)
        for number in range(1, max(samples) + 1):
            image = reader.frame(number - 1, FPS)[0]
            if number not in samples:
                continue
            row = samples[number]
            crc = zlib.crc32(image)
            va.check(row["source_crc32"] == crc, f"Movie source CRC mismatch at frame {number}")
            frame = image.view(np.uint8).reshape(hub.H, hub.W, 4)
            tile, jpeg = encode_pair(Pair(number, row["sample_us"], crc, frame, frame))
            va.check(row["tile_crc32"] == zlib.crc32(tile), f"Movie tile CRC mismatch at frame {number}")
            va.check(row["jpeg_crc32"] == zlib.crc32(jpeg) and row["jpeg_bytes"] == len(jpeg),
                     f"Movie JPEG mismatch at frame {number}")
            # projection.js places this tile in an otherwise empty BGRX raster, without an RTX marker.
            raster[s.ROI][:, :, :3] = np.frombuffer(tile, np.uint8).reshape(384, 539, 3)
            row.update(raster_sha256=sha256(raster).hexdigest(), raster_crc32=zlib.crc32(raster))


def movie_evidence(root, clip, report):
    if __package__:
        from .phone.movie import FPS, MAX_AGE_US
    else:
        from phone.movie import FPS, MAX_AGE_US
    phone = root / "phone"
    info = json.loads((phone / "movie.json").read_bytes())
    va.check(clip.is_file(), "Local movie source required")
    stamp = retention.stamp(clip.stat())
    with clip.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    va.check("source_sha256" not in info or digest == info["source_sha256"], "Movie file SHA-256 mismatch")
    start, stop = info["started_us"], info["stopped_us"]
    va.check(info["clock"] == "CLOCK_MONOTONIC" and info["fps"] == FPS and info["error"] is None
             and 0 < start < stop and 0 < info["produced"] <= 1 + (stop - start) * FPS // 1_000_000,
             "Incomplete movie session or inconsistent decoder counters")
    samples = {}
    fields = "number,sample_us,ready_us,source_crc32,tile_crc32,jpeg_crc32,jpeg_bytes"
    previous, last = 0, start
    for row in movie_records(phone / "movie-samples.csv", fields):
        n, sample, ready = row["number"], row["sample_us"], row["ready_us"]
        va.check(previous < n <= info["produced"] and last < sample <= ready <= stop
                 and ready - sample <= MAX_AGE_US, f"Invalid movie sample {n}")
        samples[n] = row
        previous, last = n, sample
    va.check(len(samples) == info["delivered"] > 0, "Movie sample log has gaps")
    previous, offers = 0, 0
    for row in movie_records(phone / "phone-streams.csv", "kind,seq,sample_us,a_us,b_us,c,bytes", "movie"):
        n = row["seq"]
        va.check(n > previous and n in samples, f"Duplicate, reordered or unknown movie offer {n}")
        sample = samples[n]
        # Transfer only the elapsed duration between the two wall-clock fields.
        offered = row["b_us"] + row["a_us"] - row["sample_us"]
        va.check(0 < row["sample_us"] <= row["a_us"] and row["b_us"] == sample["sample_us"]
                 and sample["ready_us"] <= offered <= stop
                 and row["c"] == 0 and row["bytes"] == sample["jpeg_bytes"], f"Movie offer {n} disagrees")
        sample["offer_us"] = offered
        previous = n
        offers += 1
    replay_samples(clip, samples)
    va.check(retention.stamp(clip.stat()) == stamp, "Movie changed during replay")
    ages = {n: sample["offer_us"] - sample["sample_us"] for n, sample in samples.items() if "offer_us" in sample}
    stale = [n for n, age in ages.items() if age > MAX_AGE_US]
    if stale:
        report["issues"].append(f"{len(stale)} movie offers exceeded {MAX_AGE_US} us, first sample {stale[0]}")
    report["movie_source"] = dict(file=clip.name, sha256=digest, recorded_sha256=info.get("source_sha256"),
                                   fps=FPS, samples=len(samples), offers=offers, unoffered=len(samples) - offers,
                                   max_offer_age_us=max(ages.values(), default=None), stale_offers=stale,
                                   picture_xyxy_exclusive=[712, 258, 1208, 537],
                                   scope="Sequential live.hub.Movie replay with local REPLAY label, Pair tile and "
                                   "central JPEG. Full BGRX POST and CSI signatures. A1 picture controls. "
                                   "Offer times use absolute CLOCK_MONOTONIC microseconds. No central receipt claim.")
    return samples


def identify_posts(root, replies, report):
    """After a logging gap, never infer identity by shifting the capture IDs."""
    offered = {}
    for row in json.loads((root / "cluster-source.json").read_bytes()):
        if row.get("video_id") and row["sent_us"] <= report["origin_us"] + report["end_us"]:
            offered[row["video_capture"]] = row
    by_content = defaultdict(list)
    for pos, post in enumerate(replies, 1):
        by_content[post["sha256"], post["screen"]].append((pos, post["host_us"]))
    candidates = {}
    for n, row in offered.items():
        same = by_content[row["video_sha256"], row["video_screen"]]
        candidates[n] = [i for i, t in same if 0 <= t - row["video_host_us"] <= va.AGE]
    uses = Counter(i for ids in candidates.values() for i in ids)
    resolved = {n: ids[0] for n, ids in candidates.items() if len(ids) == 1 and uses[ids[0]] == 1}
    positions = [resolved[n] for n in sorted(resolved)]
    va.check(positions == sorted(positions), "Reordered capture responses")
    report["isolated"].update(ambiguous_captures=sorted(n for n, ids in candidates.items()
                                                        if ids and n not in resolved),
                              unique_post_matches=len(resolved),
                              unassigned_posts=sorted(set(range(1, len(replies)+1)) - set(positions)))
    return resolved


def posts_for(root, source, report, *, movie_samples=None):
    """ClusterOutput numbers all accepted full-size POSTs, even those skipped by the bridge."""
    rows, status = va.read_rows(root / "browser.jsonl")
    va.check(status == "ok", "Missing or unordered BrowserFpk log")
    replies = [r for r in rows if r["event"] == "video" and r["status"] == 204 and r["size"] == va.RASTER]
    report["full_size_posts"] = len(replies)
    diagnostic = "isolated" in report
    resolved = identify_posts(root, replies, report) if diagnostic else {}
    scenes, scene_at = [], {}
    previous = None
    movie_posts, last_movie = {}, 0
    for index, row in enumerate(replies, 1):
        if row.get("projection") is None:
            previous = None
            continue
        tag = TAG.fullmatch(row["projection"])
        va.check(tag is not None, "Invalid local projection tag")
        kind, number, stamp = tag.groups()
        if movie_samples is not None and kind == "video":
            n = int(number)
            sample = movie_samples.get(n)
            va.check(n > last_movie and sample and "offer_us" in sample and sample["sample_us"] == int(stamp)
                     and sample["ready_us"] <= row["host_us"] and sample["raster_sha256"] == row["sha256"],
                     f"Video POST {index} disagrees with movie offer {n}")
            movie_posts[index] = sample
            last_movie = n
        if previous is None or kind != previous[0] or int(number) < previous[1]:
            scenes.append(dict(id=len(scenes)+1, kind=kind, first_post=index,
                               first_source_us=int(stamp)-report["origin_us"], posts=0))
        previous = kind, int(number)
        scene_at[index] = len(scenes)
        scenes[-1].update(last_post=index, last_source_us=int(stamp)-report["origin_us"],
                          posts=scenes[-1]["posts"]+1)
    report["scenes"] = scenes
    if movie_samples is not None:
        va.check(movie_posts, "No accepted movie POSTs")
        report["movie_source"].update(posts=len(movie_posts))
    captures = {}
    for row in source.values():
        if not row.get("video_id") or row["video_capture"] in captures:
            continue
        stamp = row["video_host_us"]
        number = row["video_capture"]
        if diagnostic and number not in resolved:
            continue
        index = resolved[number] if diagnostic else number
        va.check(0 < index <= len(replies), f"Missing full-size POST {number}")
        post = replies[index-1]
        va.check(post["sha256"] == row["video_sha256"] and post["screen"] == row["video_screen"]
                 and 0 <= post["host_us"] - stamp <= va.AGE, f"Capture and POST {number} disagree")
        result = dict(post_us=post["host_us"] - report["origin_us"], post_index=index,
                      projection=post.get("projection"))
        if result["projection"] is not None:
            tag = TAG.fullmatch(result["projection"])
            va.check(tag is not None, "Invalid local projection tag")
            kind, sample, host = tag.groups()
            va.check(0 < int(host) <= stamp, "Local source timestamp follows capture")
            result.update(kind=kind, number=int(sample), source_host_us=int(host), scene=scene_at[index])
            if index in movie_posts:
                record = movie_posts[index]
                va.check(record["ready_us"] <= stamp <= record["sample_us"] + 500_000
                         and record["raster_crc32"] == row["video_crc32"],
                         f"Movie capture {number} disagrees with replay")
                result["movie_sample"] = record
        captures[number] = result
    report["offered_captures"] = dict(Counter(r.get("kind", "untagged") for r in captures.values()))
    if movie_samples is not None:
        report["movie_source"]["captures"] = report["offered_captures"].get("video", 0)
    return captures


def edges(root, report, projection, latches, *, diagnose=False, movie_source=None):
    events, source, paired, wrappers, rasters, planes, groups, published, pubs = mp.recording(
        root, report, isolate=diagnose)
    samples = movie_evidence(root, movie_source, report) if movie_source is not None else None
    posts = posts_for(root, source, report, movie_samples=samples)
    owners = {}
    for player in (mp.PLAYER, mp.RADIO_PLAYER):
        found = mp.ownership(events, source, paired, wrappers, groups, report["origin_us"], player=player)
        va.check(owners.keys().isdisjoint(found), "Conflicting player ownership")
        owners.update(found)
    stages = {"offered": source.keys(), "dma": {r["seq"] for r in events["csi.dma"]},
              "decoded": paired.keys(), "uploaded": wrappers.keys(), "owned": {o["seq"] for o in owners.values()}}
    for scene in report["scenes"]:
        scene["captures"] = {}
        for stage, seqs in stages.items():
            scene["captures"][stage] = len({source[n]["video_capture"] for n in seqs
                                            if posts.get(source[n].get("video_capture"), {}).get("scene") == scene["id"]})
    excluded = Counter()
    changes = []
    acknowledgments = iter(events.get("vehicle.spi_ack", []))
    ack, following = None, next(acknowledgments, None)
    for latch, owner in sorted(owners.items()):
        if latches and latch not in latches:
            excluded["unrequested"] += 1
            continue
        if diagnose and owner["capture"] not in posts:
            excluded["unbound_capture"] += 1
            continue
        tag = posts[owner["capture"]]
        if projection and (not tag["projection"] or projection not in ("all", tag["kind"])):
            excluded["filter"] += 1
            continue
        if latch - 1 not in groups:
            excluded["missing_predecessor"] += 1
            continue
        row, prev = groups[latch][0], groups[latch - 1][-1]
        elapsed = row["published_us"] - owner["capture_us"]
        if row["sha256"] == prev["sha256"]:
            excluded["repeat"] += 1
        elif not 0 < elapsed <= va.AGE:
            excluded["stale"] += 1
        elif owner["previous_swap_us"] is None or owner["wrapper_us"] <= owner["previous_swap_us"]:
            excluded["no_new_texture"] += 1
        else:
            entry = dict(**tag, player=source[owner["seq"]]["video_screen"], source=owner,
                         a1=row, previous=prev, capture_to_publication_us=elapsed,
                         capture_to_latch_us=row["us"] - owner["capture_us"])
            if tag["projection"]:
                entry["source_to_publication_us"] = report["origin_us"] + row["published_us"] - tag["source_host_us"]
                while following and following["us"] <= row["us"]:
                    ack, following = following, next(acknowledgments, None)
                if ack:
                    entry["last_spi_ack_before_latch"] = ack
            changes.append(entry)
    report.update(owned_latches=len(owners), excluded_latches=dict(excluded))
    if latches:
        report["missing_latches"] = sorted(set(latches) - {item["a1"]["latch"] for item in changes})
    return changes, rasters, planes, published, pubs


def pixels_only(root, pairs):
    """No inferred ownership, timestamps or claims about a live session."""
    def load(prefix, index, width, store):
        choices = [root / f"{prefix}-{index:0{width}d}{ext}" for ext in va.RASTER_SUFFIXES]
        path, = [p for p in choices if p.exists()]
        raw = capture.decode(path)
        va.check(prefix != "csi" or not any(raw[3::4]), "Nonzero BGRX padding")
        digest = sha256(raw).hexdigest()
        store[digest] = path, zlib.crc32(raw)
        return digest

    changes, rasters, planes = [], {}, {}
    for video, frame in pairs:
        va.check(video > 0 and frame > 0, "Positive video and frame IDs required")
        changes.append(dict(source=dict(video_id=video, source_sha256=load("csi", video, 4, rasters)),
                            a1=dict(publication_frame=frame, sha256=load("live", frame, 6, planes))))
    return changes, rasters, planes, {}, {}


def rgb(raw):
    return np.frombuffer(raw, np.uint8).reshape(s.HEIGHT, s.WIDTH, 4)[:, :, 2::-1]


def save_png(directory, frame, raw):
    name = f"a1-{frame:06}.png"
    path = directory / name
    if not path.exists():
        Image.frombytes("RGB", SIZE, raw, "raw", "BGRX").save(path, compress_level=1)
    with Image.open(path) as restored:
        va.check(restored.mode == "RGB" and restored.size == SIZE
                 and restored.tobytes() == rgb(raw).tobytes(), "PNG differs from native A1")
    return name


def summary(values):
    samples = sorted(values)
    if samples:
        return dict(median=median(samples), p95=samples[(95 * len(samples) - 1) // 100], maximum=samples[-1])


def timing(changes):
    """Measure content changes, not GPU swaps, repeated publications or decoder FPS."""
    groups = defaultdict(list)
    for item in changes:
        if item["verified"]:
            groups[item.get("kind", item["player"])].append(item)

    result = {}
    for kind, group in groups.items():
        span = group[-1]["a1"]["published_us"] - group[0]["a1"]["published_us"]
        row = dict(changes=len(group), first_to_last_us=span,
                   changes_per_host_second=(len(group) - 1) * 1e6 / span if span > 0 else None)
        for key in ("capture_to_latch_us", "capture_to_publication_us", "source_to_publication_us"):
            if key in group[0]:
                row[key] = summary(item[key] for item in group)
        result[kind] = row
    return result


def scene_results(report, changes):
    """Split bursts on source changes, preserving the original player verdict."""
    for scene in report["scenes"]:
        rows = [r for r in changes if r.get("scene") == scene["id"]]
        verified = [r for r in rows if r["centre"]["verified"]]
        scene.update(candidate_latches=len(rows), full_player_verified=sum(r["verified"] for r in rows),
                     centre_verified=len(verified), distinct_centres=len({r["centre"]["rgb_sha256"] for r in verified}),
                     centre_exact=sum(r["centre"]["pixels"]["different_pixels"] == 0 for r in rows),
                     centre_different_pixels=sum(r["centre"]["pixels"]["different_pixels"] for r in rows),
                     centre_error_rows=sorted({y for r in rows for y in r["centre"]["error_rows"]}),
                     inset_exact=sum(r["inset"]["pixels"]["different_pixels"] == 0 for r in rows),
                     inset_discriminating=sum(r["inset"]["verified"] for r in rows),
                     centre_tested_pixels=496 * 384 * len(rows))
        if "movie_source" in report and scene["kind"] == "video":
            films = [r["movie_picture"] for r in rows]
            scene.update(movie_verified=sum(p["verified"] for p in films),
                         movie_different_pixels=sum(p["pixels"]["different_pixels"] for p in films),
                         movie_distinct=len({p["rgb_sha256"] for p in films if p["verified"]}))
        if not verified:
            continue
        times = [r["a1"]["published_us"] for r in verified]
        gaps = [b - a for a, b in zip(times, times[1:])]
        scene.update(first_frame=verified[0]["a1"]["publication_frame"], last_frame=verified[-1]["a1"]["publication_frame"],
                     first_published_us=times[0], last_published_us=times[-1], gaps_us=summary(gaps),
                     gaps_over_100ms=sum(x > 100_000 for x in gaps),
                     changes_per_second=len(gaps)*1e6/sum(gaps) if gaps else None,
                     source_to_capture_us=summary(report["origin_us"] + r["source"]["capture_us"] - r["source_host_us"]
                                                  for r in verified),
                     capture_to_publication_us=summary(r["capture_to_publication_us"] for r in verified),
                     source_to_publication_us=summary(r["source_to_publication_us"] for r in verified))


def region(expected, current, previous, bc, roi, mixed):
    predicted, actual = expected[roi], rgb(current)[s.ROI][roi]
    measured = dict(rgb_sha256=sha256(actual.tobytes()).hexdigest(),
                    pixels=s.compare(predicted, actual),
                    previous_pixels=s.compare(predicted, rgb(previous)[s.ROI][roi]),
                    bc_pixels=s.compare(predicted, rgb(bc)[s.ROI][roi]))
    measured["verified"] = (mixed > 0 and bool(np.any(predicted != predicted[0, 0]))
                            and measured["pixels"]["different_pixels"] == 0
                            and measured["previous_pixels"]["different_pixels"] > 0
                            and measured["bc_pixels"]["different_pixels"] > 0)
    if roi == CENTRE:
        measured["error_rows"] = (np.flatnonzero(np.any(predicted != actual, axis=(1, 2))) + s.TOP).tolist()
    return measured


def compare(root, report, changes, rasters, planes, out, *, diagnostic, geometry_reference=None):
    if geometry_reference is None:
        w, scale, costs, pipeline = s.pipeline(root)
        coords, stats = s.geometry(w, scale, True, costs)
        va.check(stats["matching_cost_samples"] == pipeline["active_samples"] > 0, "Inconsistent FP16 geometry")
    else:
        from rtx.pixels import matching_geometry
        coords, stats, pipeline = matching_geometry(root, geometry_reference)
    report.update(pipeline=pipeline, geometry=stats, centre_xyxy_exclusive=[712, 206, 1208, 590])
    if report.get("scenes"):
        report.update(exploratory_inset_xyxy_exclusive=[712, 224, 1208, 560],
                      exploratory_scope="Inset chosen after inspecting the upper and lower strips in L953. "
                      "No effect on the centre, player or run verdict.",
                      needle_scope="Classic angle estimates from A1 pixels. Last SPI ACK is context only. "
                      "No inference of settling or command latency.")

    def compare_one(item, directory):
        owner, row = item["source"], item["a1"]
        digest = owner["source_sha256"]
        csi = va.pixels_for(rasters, digest)
        a1 = va.pixels_for(planes, row["sha256"])
        color, mixed = s.filtered(rgb(csi), coords)
        expected = s.quantize(color, True)
        result = s.compare(expected, rgb(a1)[s.ROI])
        item.update(csi_file=rasters[digest][0].name, a1_file=planes[row["sha256"]][0].name,
                    roi_rgb_sha256=sha256(rgb(a1)[s.ROI].tobytes()).hexdigest(),
                    nonuniform_neighborhoods=mixed, pixels=result)
        if not diagnostic:
            previous = va.pixels_for(planes, item["previous"]["sha256"])
            bc = va.pixels_for(planes, owner["bc"]["sha256"])
            item["previous_pixels"] = s.compare(expected, rgb(previous)[s.ROI])
            item["bc_pixels"] = s.compare(expected, rgb(bc)[s.ROI])
            item["same_position_full_frame"] = va.overlap(csi, bc, a1)
            item["verified"] = (mixed > 0 and result["different_pixels"] == 0
                                and item["previous_pixels"]["different_pixels"] > 0
                                and item["bc_pixels"]["different_pixels"] > 0)
            if item.get("projection"):
                # The two arcs can cover the outer columns on the classic layout.
                # Retain those errors above. Independently test the fixed 496-px centre.
                item["centre"] = region(expected, a1, previous, bc, CENTRE, mixed)
                item["inset"] = region(expected, a1, previous, bc, INSET, mixed)
                item["needles"] = dials.read(a1)
                if "movie_sample" in item:
                    sample = item["movie_sample"]
                    va.check(sample["raster_sha256"] == digest and sample["raster_crc32"] == owner["source_crc32"],
                             f"Movie CSI {owner['seq']} disagrees with replay")
                    item["movie_picture"] = region(expected, a1, previous, bc, FILM, mixed)
        if directory:
            item["png"] = save_png(directory, row["publication_frame"], a1)
        return item

    option = os.environ.get("A3_PROOF_PIXEL_WORKERS", "1")
    va.check(re.fullmatch("[1-8]", option), "A3_PROOF_PIXEL_WORKERS must be 1..8")
    workers = min(int(option), len(changes))
    if diagnostic or "isolated" in report:
        workers = 1
    if workers > 1 and out:
        # Keep the original read-back check for repeated or pre-existing PNG names.
        frames = {i["a1"]["publication_frame"] for i in changes}
        if len(frames) != len(changes) or any(out.glob("a1-*.png")):
            workers = 1
    if workers <= 1:
        for item in changes:
            compare_one(item, out)
    else:
        with ExitStack() as stack:
            stage = None
            if out:
                Image.preinit()
                stage = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=out)))
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=workers))
            # Bound pending results and commit PNGs, updates and errors in trace order.
            for start in range(0, len(changes), 2 * workers):
                batch = changes[start:start + 2 * workers]
                futures = [pool.submit(compare_one, item.copy(), stage) for item in batch]
                for item, future in zip(batch, futures):
                    result = future.result()
                    if out:
                        (stage / result["png"]).rename(out / result["png"])
                    item.update(result)

    distinct = {i["roi_rgb_sha256"] for i in changes if not diagnostic and i["verified"]}
    report.update(samples=changes, exact_rgb=sum(i["pixels"]["different_pixels"] == 0 for i in changes),
                  distinct_verified_roi=len(distinct), verified_changes=sum(i.get("verified", False) for i in changes))
    report["multiple_verified"] = len(distinct) >= 2
    report["passed"] = (report["multiple_verified"] and report["verified_changes"] == len(changes)
                        and not report.get("missing_latches"))
    if diagnostic:
        report["status"] = "pixels_only"
    else:
        scene_results(report, changes)
        if "movie_source" in report:
            pictures = [i["movie_picture"] for i in changes if i.get("kind") == "video"]
            verified = [p for p in pictures if p["verified"]]
            count = len({p["rgb_sha256"] for p in verified})
            uncovered = [scene["id"] for scene in report["scenes"]
                         if scene["kind"] == "video" and not scene["candidate_latches"]]
            passed = (len(verified) == len(pictures) and count >= 2 and not report.get("missing_latches")
                      and not report["movie_source"]["stale_offers"]
                      and (not uncovered or bool(report.get("requested_latches"))))
            report["movie_source"].update(candidate_latches=len(pictures), verified_latches=len(verified),
                                          distinct_pictures=count, tested_pixels=496 * 279 * len(pictures),
                                          scenes_without_candidates=uncovered,
                                          different_pixels=sum(p["pixels"]["different_pixels"] for p in pictures),
                                          verified=passed)
            report["passed"] = report["passed"] and passed
        report["verified_change_timing"] = timing(changes)
        report["status"] = "verified" if report["passed"] else "partial" if report["verified_changes"] else "insufficient"


def movie(directory, frames, end):
    """Use the host publication clock as the microsecond PTS time base."""
    start = frames[0]["published_us"]
    stamps = [r["published_us"] for r in frames] + [end]
    deltas = [b - a for a, b in zip(stamps, stamps[1:])]
    va.check(min(deltas) > 0, "Non-increasing publication time")
    with (directory / "frames.txt").open("x") as stream:
        for r, dt in zip(frames, deltas):
            stream.write(f"file a1-{r['publication_frame']:06}.png\noption framerate 1000000\nduration {dt / 1e6:.6f}\n")
    # The concat demuxer ignores the last duration. Explicitly carry the final
    # measured hold into the muxer. x264's nominal rate only sets codec level.
    final = f"setts=duration='if(eq(N,{len(frames)-1}),{deltas[-1]},DURATION)'"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "concat", "-safe", "0", "-i", "frames.txt",
                    "-an", "-fps_mode", "passthrough", "-enc_time_base", "1:1000000", "-video_track_timescale",
                    "1000000", "-c:v", "libx264", "-x264-params", "fps=30/1:force-cfr=0", "-threads", "4",
                    "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "15", "-bf", "0", "-bsf:v", final,
                    "-movflags", "+faststart", "a1.mp4"], cwd=directory, check=True)
    info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-of", "json", "-show_entries",
                      "stream=codec_name,pix_fmt,width,height,time_base:packet=pts,duration", "a1.mp4"], cwd=directory))
    stream, = info["streams"]
    va.check(stream["codec_name"] == "h264" and stream["pix_fmt"] == "yuv420p"
             and (stream["width"], stream["height"]) == SIZE and stream["time_base"] == "1/1000000"
             and [(r["pts"], r["duration"]) for r in info["packets"]] ==
             [(t - start, dt) for t, dt in zip(stamps, deltas)], "MP4 changed the A1 timing or format")
    (directory / "frames.txt").unlink()
    with (directory / "a1.mp4").open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    return dict(file="a1.mp4", sha256=digest,
                start_us=start, end_us=end, duration_us=end-start, encoded_frames=len(frames),
                scope="Lossy H.264 preview of recorded A1 publications at their original timestamps. "
                "The last image is held through gaps. No interpolation. Use PNGs for lossless screenshots.",
                frames=frames)


def export_movie(out, report, planes, published, pubs):
    diagnostic = "isolated" in report
    selected = [r["a1"]["publication_frame"] for r in report["samples"] if diagnostic or r.get("verified")]
    if len(selected) < 2 or not (diagnostic or report["multiple_verified"]):
        return
    first, last = selected[0], selected[-1]
    rows = []
    unattributed, omitted = [], []
    end = report["end_us"]
    for frame, row in published.items():
        if frame < first:
            continue
        if frame > last:
            end = row["host_us"] - report["origin_us"]
            break
        if frame in pubs:
            rows.append(pubs[frame])
        elif diagnostic and "plane_sample_us" in row:
            # capture.publication_planes already checked the archive digest,
            # frame identities and plane observations. Never impute a latch.
            rows.append(dict(publication_frame=frame, latch=None, sha256=row["sha256"],
                             published_us=row["host_us"] - report["origin_us"]))
            unattributed.append(frame)
        else:
            omitted.append(frame)
    frames, temporary = [], []
    for r in rows:
        if frames and frames[-1]["sha256"] == r["sha256"]:
            continue
        frame = r["publication_frame"]
        if not (out / f"a1-{frame:06}.png").exists():
            temporary.append(save_png(out, frame, va.pixels_for(planes, r["sha256"])))
        frames.append(dict(publication_frame=frame, latch=r["latch"], published_us=r["published_us"],
                           sha256=r["sha256"]))
    video = movie(out, frames, end)
    for name in temporary:
        (out / name).unlink()
    gaps = [b["published_us"] - a["published_us"] for a, b in zip(rows, rows[1:])]
    video.update(verified_publications=len(rows)-len(unattributed), plane_only_frames=unattributed,
                 max_publication_gap_us=max(gaps), publication_gaps_us=summary(gaps),
                 publication_gaps_over_100ms=sum(x > 100_000 for x in gaps),
                 omitted_publications=len(omitted), omitted_frames=omitted)
    report["movie"] = video


def run_path(root):
    root = Path(root)
    if len(root.parts) == 1 and re.fullmatch(r"L\d{3,5}", root.name):
        root = transition.RUNS / root
    return Path(os.path.abspath(root))


def analyze(root, out=None, *, projection=None, pairs=None, latches=None, diagnose=False, movie_source=None,
            geometry_reference=None):
    root = run_path(root)
    va.check(not diagnose or (projection and not pairs), "Diagnostic export requires --projection")
    va.check(movie_source is None or (not pairs and not diagnose and projection in (None, "all", "video")),
             "--movie-source requires a strict trace and a filter that includes video")
    report = dict(run=root.name, status="invalid", passed=False, issues=[], projection_filter=projection,
                  requested_latches=latches,
                  clock="CLOCK_MONOTONIC, microseconds relative to origin_us except source_host_us",
                  roi_xyxy_exclusive=mp.BODY, scope="FP16 startup matrix hypothesis, bilinear RGB, no tolerance. "
                  "Require nonuniform sampling and different pixels on previous and BC controls. "
                  "X padding and pixels outside the player are excluded from the projection test. "
                  "HYBRID emulation. No handset or official CarPlay claim.")
    if pairs:
        report["limitations"] = "User-selected pixels only. No verification of capture, timing, session, DMA or ownership."
    else:
        retention.check_run(root)
    before = transition.snapshot(root)
    if pairs:
        changes, rasters, planes, published, pubs = pixels_only(root, pairs)
    else:
        changes, rasters, planes, published, pubs = edges(root, report, projection, latches, diagnose=diagnose,
                                                          movie_source=Path(movie_source) if movie_source is not None else None)
    compare(root, report, changes, rasters, planes, out, diagnostic=bool(pairs),
            geometry_reference=geometry_reference)
    if diagnose:
        report.update(status="diagnostic", passed=False,
                      limitations="Partial trace only. Stale unconsumed offers and missing or ambiguous POSTs "
                      "are excluded. All DMA events replayed. A1-only frames have no attributed latch. "
                      "Centre results do not override the full player's verdict or the K28 failures.")
    if out and not pairs:
        export_movie(out, report, planes, published, pubs)
    va.check(before == transition.snapshot(root), "Recording changed during analysis")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run", type=Path, help="Closed Linux run ID or directory")
    parser.add_argument("--out", type=Path, help="New directory for report.json, A1 PNGs and a verified VFR preview")
    parser.add_argument("--movie-source", type=Path, metavar="FILE", help="Replay the paired local film through A1")
    parser.add_argument("--geometry-reference", type=Path,
                        help="CPU cost trace for a GPU run with bit-identical projection and viewport")
    parser.add_argument("--diagnose", action="store_true", help="Isolate missing replies and unused stale offers. Always exits nonzero.")
    parser.add_argument("--latches", nargs="+", type=int, help="Require every listed latch, in addition to the filter")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--projection", choices=("all", "video", "navigation", "phone"),
                      help="Only full-size POSTs tagged with a local source (all = any tag)")
    mode.add_argument("--pixels-only", type=int, nargs=2, action="append", metavar=("CSI_ID", "A1_FRAME"),
                      help="Explicit unverified comparison of archived files when logs are incomplete")
    args = parser.parse_args()
    os.umask(0o077)
    if args.latches and (args.pixels_only or min(args.latches) <= 0 or len(set(args.latches)) != len(args.latches)):
        parser.error("--latches requires distinct positive latch IDs and cannot be used with --pixels-only")
    root = run_path(args.run)
    options = dict(projection=args.projection, pairs=args.pixels_only, latches=args.latches, diagnose=args.diagnose,
                   movie_source=args.movie_source, geometry_reference=args.geometry_reference)
    try:
        if args.out:
            dest = args.out.resolve()
            va.check(not dest.exists() and not dest.is_relative_to(root.resolve()), "Use a new directory outside the run")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
                work = Path(temp) / "evidence"
                work.mkdir()
                result = analyze(root, work, **options)
                (work / "report.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
                work.rename(dest)
        else:
            result = analyze(root, **options)
    except (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, AttributeError, csv.Error,
            RuntimeError, zlib.error, subprocess.CalledProcessError) as exc:
        result = dict(run=root.name, status="invalid", passed=False, issues=[f"{type(exc).__name__}: {exc}"])
    print(json.dumps(result, indent=2, allow_nan=False))
    return 2 if result["status"] == "invalid" else int(not result["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
