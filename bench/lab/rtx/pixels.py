"""Recover A1 pixels and pair the synthetic marker, CSI inputs and instrument readings."""
import csv
from collections import Counter, defaultdict
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import re
import sys
import zlib

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dials
from phone.head_unit import AREA, HEIGHT, MARK_BITS, MARK_CELL, WIDTH, read_mark


def decode(path):
    return zlib.decompress(path.read_bytes()) if path.suffix == ".zlib" else path.read_bytes()


def responses(events, shown):
    """Measure a command only if the expected change is present in a verified raster."""
    outcomes = []
    commands = [event for event in events if event["name"] == "command" and event["kind"] in ("content", "act")]
    for i, event in enumerate(commands):
        start = event["us"]
        end = commands[i + 1]["us"] if i + 1 < len(commands) else float("inf")
        previous = next((r for r in reversed(shown) if r["capture_us"] < start), None)
        value = event["value"]
        if event["kind"] == "content":
            key, expected = "content", value
        elif value in ("call", "answer", "hangup"):
            key, expected = "call", {"call": "ringing", "answer": "active", "hangup": "idle"}[value]
        elif value == "next" and previous:
            key, expected = "track", None
        else:
            continue
        for row in shown:
            if not start <= row["csi_us"] <= row["capture_us"] < end:
                continue
            if (row[key] == expected if expected is not None else row[key] != previous[key]):
                outcomes.append(dict(command=value, frame=row["frame"], value=row[key],
                                     observed_ms=round((row["capture_us"] - start) / 1000, 2)))
                break
        else:
            outcomes.append(dict(command=value, frame=None))
    return outcomes


def inspect_frames(source):
    """Verify every stage even when the phone picture never reaches the visible A1 plane."""
    def read(name):
        return json.loads((source / name).read_bytes())

    checks = {s["state"]["frame"]: s for s in read("plane-confirmations.json")["samples"]}
    publications = read("published.json")
    options = read("experiment.json")["args"]
    ring = options.get("csi_ring") == "True"
    movie = options.get("phone_movie") not in (None, "None", "")
    with (source / "phone-streams.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    watches = {int(r["c"]): r for r in rows if r["kind"] == "a1"}
    rasters = {int(r["seq"]): r for r in rows if r["kind"] == "raster"}
    uploads = {}
    log = "phone-source.json" if (source / "phone-source.json").is_file() else "cluster-source.json"
    offered = {item["frame"]: item for item in read(log)}
    checked_crc = dma_frames = before_return = 0
    with (source / "qemu.log").open(errors="replace") as stream:
        for line in stream:
            if not line.startswith("APL CSI frame="):
                continue
            data = dict(re.findall(r"(\w+)=(\w+)", line))
            video_id = int(data["video_id"])
            if not video_id:
                continue
            item = offered[int(data["seq"])]
            dma_us = int(data["host_us"])
            assert item["source"] == "SIMULATED" and item["video_id"] == video_id
            assert int(data["faults"]) == int(data["invalid"]) == 0
            assert int(data["video_bytes"]) == WIDTH * HEIGHT * 4
            dma_frames += 1
            sent_us = item.get("sent_us", item["host_us"])
            assert item["host_us"] <= min(dma_us, sent_us)
            if dma_us < sent_us:
                # The ring can be consumed before the writer samples its post-publication clock.
                assert ring
                before_return += 1
            if "video_crc32" in item:
                assert int(data["video_crc"], 16) == item["video_crc32"]
                assert int(data["band"], 16) == item["crc32"]
                checked_crc += 1
            uploads.setdefault(video_id, dict(item, dma_us=dma_us))
    x, y, w, h = AREA
    codes, movie_crc = {}, {}
    for path in sorted([*source.glob("live-*.bgrx"), *source.glob("live-*.bgrx.zlib")]):
        raw = decode(path)
        digest = hashlib.sha256(raw).hexdigest()
        frame = int(path.name.split("-")[1].split(".")[0])
        assert checks[frame]["sha256"] == digest
        image = np.frombuffer(raw, np.uint8).reshape(HEIGHT, WIDTH, 4)
        code = read_mark(image, x + w // 2 - MARK_BITS * MARK_CELL // 2, y + h - 36)
        codes[digest] = code, path
        if movie and code is not None:
            # Only the internal 461 × 259 picture. Exclude both dials, edges and the marker at y=554.
            movie_crc[digest] = zlib.crc32(image[270:529, 730:1191, :3].tobytes())
    shown, missing, unmatched = [], [], []
    for row in publications:
        frame, digest = row["frame"], row["sha256"]
        check = checks[frame]
        assert check["sha256"] == digest and check["monotonic_us"] == row["monotonic_us"]
        assert check["state"]["planeEnables"] == ["A1"] and check["state"]["mode"] == "pixels"
        marker, path = codes[digest]
        if marker is None:
            missing.append(frame)
            continue
        watch = watches.get(frame)
        seq = int(watch["seq"]) if watch else -1
        if seq == -1 or seq & 4095 != marker or seq not in rasters:
            unmatched.append(frame)
            continue
        raster = rasters[seq]
        upload = uploads.get(int(raster["c"]))
        if not upload or upload["dma_us"] > row["monotonic_us"] or raster["sample_us"] != watch["sample_us"]:
            unmatched.append(frame)
            continue
        if "phone_seq" in upload:
            assert upload["phone_seq"] == seq
        shown.append(dict(frame=frame, source=path.name, sha256=digest, marker=marker, seq=seq,
                          context=upload["context"], video_id=upload["video_id"], capture_us=row["monotonic_us"],
                          content=upload.get("content"), call=upload.get("call"), track=upload.get("track"),
                          csi_us=upload["host_us"], dma_us=upload["dma_us"],
                          delay_us=int(watch["a_us"]) - int(raster["sample_us"])))
        if movie and upload.get("content") == "video":
            assert seq & (1 << 31) and "video_crc32" in upload, "Missing movie sequence or DMA source CRC"
            shown[-1].update(picture_crc32=movie_crc[digest], sample_us=int(watch["sample_us"]),
                             video_crc32=upload["video_crc32"])
    assert len(checks) == len(publications) and len(publications) == len(shown) + len(missing) + len(unmatched)
    assert all(row["delay_us"] >= 0 for row in shown)
    evidence = dict(publications=len(publications), unique_pixels=len(codes), no_marker=len(missing),
                    unmatched=unmatched, matched=len(shown), rasters=len(rasters), dma_frames=dma_frames,
                    dma_video_ids=len(uploads), checked_dma_source_crc=checked_crc, dma_before_send_return=before_return)
    return publications, codes, shown, evidence


def matching_geometry(run, reference):
    """Use a reference cost trace only when both projection matrices match bit for bit."""
    import sampling

    def upright(root):
        found, matrix = [], None
        with (root / "qemu.log").open("rb") as stream:
            for number, line in enumerate(stream, 1):
                if line.startswith(b"APL cost ") and b" ps=24371b2e " in line and root == run:
                    raise ValueError("This capture has local cost samples, omit --geometry-reference")
                if line.startswith(b"APL pipeline draw "):
                    matrix = None
                elif line.startswith(b"APL pipeline vs.relative "):
                    matrix = (number, bytes.fromhex(b"".join(line.split()[4:]).decode("ascii")))
                elif matrix and line.startswith(b"APL pipeline viewport "):
                    start, relative = matrix
                    matrix = None
                    viewport = bytes.fromhex(b"".join(line.split()[4:]).decode("ascii"))
                    if len(relative) != 64 or len(viewport) != 64:
                        raise ValueError(f"Malformed projection at {root.name}:{number}")
                    transform = np.frombuffer(relative, ">f4")
                    view = np.frombuffer(viewport, ">f4")
                    if (transform[15] > 0 and tuple(view[:2]) == (WIDTH / 2, -HEIGHT / 2)
                            and np.array_equal(view[3:5], abs(view[:2]))
                            and np.array_equal(transform[[0, 5]], transform[15] / view[:2])):
                        found.append((start, number, relative, viewport))
        if len(found) != 1:
            raise ValueError(f"Expected one upright projection in {root.name}, found {len(found)}")
        return found[0]

    run = run.resolve(strict=True)
    if not reference:
        w, scale, costs, pipeline = sampling.pipeline(run)
        coords, geometry = sampling.geometry(w, scale, True, costs)
        if geometry["matching_cost_samples"] != pipeline["active_samples"]:
            raise ValueError("Recorded raster cost does not match the FP16 geometry")
        return coords, geometry, dict(pipeline, cost_source=run.name)
    reference = reference.resolve(strict=True)
    w, scale, costs, pipeline = sampling.pipeline(reference)
    coords, geometry = sampling.geometry(w, scale, True, costs)
    if not geometry["matching_cost_samples"] == pipeline["active_samples"] > 0:
        raise ValueError("The reference lacks verified active FP16 costs")
    current, calibrated = upright(run), upright(reference)
    if calibrated[:2] != (pipeline["matrix_line"], pipeline["viewport_line"]) or current[2:] != calibrated[2:]:
        raise ValueError("Projection or viewport matrix differs from the reference")
    geometry["reference_matching_cost_samples"] = geometry.pop("matching_cost_samples")
    return coords, geometry, dict(matrix_line=current[0], viewport_line=current[1], cost_source=reference.name,
                                  cost_samples=0, active_samples=0, reference=pipeline,
                                  matrix_sha256=hashlib.sha256(current[2]).hexdigest(),
                                  viewport_sha256=hashlib.sha256(current[3]).hexdigest())


def replay_movie(run, clip, samples, film, geometry_reference=None):
    """Rebuild numbered pictures independently and compare both the full M14 window and the film."""
    import sampling
    from live.feed import Pair
    from live.hub import Movie
    from phone.movie import encode_pair, frame_bgrx

    clip = clip.resolve(strict=True)
    if not clip.is_file():
        raise ValueError("Choose a local movie file")
    decoder = json.loads((run / "movie.json").read_bytes())
    fps = decoder["fps"]
    if fps not in (30, 60) or decoder["error"] or len(samples) != decoder["delivered"]:
        raise ValueError("Incomplete movie decoder record")
    by_number = defaultdict(list)
    for row in film:
        by_number[row["seq"] & 0x7fffffff].append(row)
    last = max((s["number"] for s in samples.values()), default=0)
    if not 0 < last <= decoder["produced"] or any(n <= 0 or n > last for n in by_number):
        raise ValueError("Movie picture index outside the recorded range")
    coords, geometry, pipeline = matching_geometry(run, geometry_reference)
    with clip.open("rb") as stream:
        clip_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    if decoder.get("source_sha256", clip_sha) != clip_sha:
        raise ValueError("The clip differs from the decoder input")
    session = run / "dual/session.json"
    if session.is_file() and json.loads(session.read_bytes())["movie"]["sha256"] != clip_sha:
        raise ValueError("The source clip differs from the archived movie digest")
    checked, source_misses, tile_misses, csi_misses = [], [], [], []
    decoded_sha = hashlib.sha256()
    with ExitStack() as stack:
        source = Movie(stack, clip, fps, audio=False, frames=None)
        # LABVID01 numbers are one-based. CRC values repeat when the clip loops.
        # Never search for a different frame that would happen to match the output.
        for number in range(1, last + 1):
            image = source.frame(number - 1, fps)[0]
            decoded_sha.update(image)
            seq = (1 << 31) | number
            sample = samples.get(seq)
            if sample is None:
                continue
            crc = zlib.crc32(image)
            if sample["source_crc32"] != crc:
                source_misses.append(number)
                continue
            image = image.view(np.uint8).reshape(720, 1280, 4)
            tile, jpeg = encode_pair(Pair(number, sample["sample_us"], crc, image, image))
            if sample["jpeg_crc32"] != zlib.crc32(jpeg) or sample["jpeg_bytes"] != len(jpeg):
                raise ValueError(f"Incorrect central JPEG for decoded picture {number}")
            if sample["tile_crc32"] != zlib.crc32(tile):
                tile_misses.append(number)
                continue
            if number not in by_number:
                continue
            canvas = frame_bgrx(tile, seq, AREA)
            if any(row["video_crc32"] != zlib.crc32(canvas) for row in by_number[number]):
                csi_misses.append(number)
                continue
            rgb = np.frombuffer(canvas, np.uint8).reshape(HEIGHT, WIDTH, 4)[:, :, 2::-1]
            expected = sampling.quantize(sampling.filtered(rgb, coords)[0], True)
            for row in by_number[number]:
                raw = decode(run / row["source"])
                if hashlib.sha256(raw).hexdigest() != row["sha256"]:
                    raise ValueError(f"Changed A1 raster at frame {row['frame']}")
                actual = np.frombuffer(raw, np.uint8).reshape(HEIGHT, WIDTH, 4)[sampling.ROI][:, :, 2::-1]
                picture = np.s_[52:331, 21:517]
                checked.append(dict(number=number, frame=row["frame"], video_id=row["video_id"],
                                    a1_sha256=row["sha256"], csi_crc32=row["video_crc32"],
                                    rgb_sha256=hashlib.sha256(actual.tobytes()).hexdigest(),
                                    window=sampling.compare(expected, actual),
                                    film=sampling.compare(expected[picture], actual[picture])))
    report = dict(clip_sha256=clip_sha, decoded_frames=last, decoded_sha256=decoded_sha.hexdigest(),
                  decoder_samples=len(samples), bad_source_crc=source_misses, bad_tile_crc=tile_misses,
                  bad_csi_crc=csi_misses, pipeline=pipeline, geometry=geometry, pairs=checked)
    for key, rect in (("window", AREA), ("film", [712, 258, 496, 279])):
        report[key] = dict(xywh=rect, frames=len(checked), pixels=len(checked) * rect[2] * rect[3],
                           different_pixels=sum(r[key]["different_pixels"] for r in checked),
                           max_channel_error=max((r[key]["max_channel_error"] for r in checked), default=None))
    report["verified"] = (len(checked) == len(film) > 0 and not (source_misses or tile_misses or csi_misses)
                          and report["window"]["different_pixels"] == 0)
    return report


def verify(source, result):
    run = source.name
    result.mkdir(parents=True)

    def read(name):
        return json.loads((source / name).read_bytes())

    publications, codes, shown, evidence = inspect_frames(source)
    assert shown, "No attributed CSI marker on A1"
    distinct = {r["seq"]: r for r in reversed(shown)}
    latencies = [r["delay_us"] / 1000 for r in distinct.values()]
    selected = [shown[0], shown[-1]]
    ready = next(e["us"] for e in read("phone-events.json") if e["name"] == "ready")
    for step in read("experiment.json")["args"]["phone"].split(","):
        stamp = ready + round((float(step.split(":", 1)[0]) + 3) * 1_000_000)
        later = next((r for r in publications if r["monotonic_us"] >= stamp), None)
        if later:
            selected.append(dict(frame=later["frame"], source=codes[later["sha256"]][1].name))
    for row in selected:
        raw = decode(source / row["source"])
        dest = result / f"A1-{row['frame']:06}.png"
        Image.frombuffer("RGB", (WIDTH, HEIGHT), raw, "raw", "BGRX").save(dest)
        rgb = np.frombuffer(raw, np.uint8).reshape(HEIGHT, WIDTH, 4)[:, :, 2::-1]
        assert np.array_equal(np.asarray(Image.open(dest)), rgb)
    report = dict(run=run, category="HYBRID", source="SIMULATED", plane="A1", publications=len(publications),
                  unique_pixels=len(codes), no_marker=evidence["no_marker"], unmatched=evidence["unmatched"], matched=len(shown),
                  distinct_phone_frames=len(distinct), contexts=dict(Counter(r["context"] for r in shown)),
                  contents=dict(Counter(r["content"] for r in shown if r["content"])),
                  dma_video_ids=evidence["dma_video_ids"], checked_dma_source_crc=evidence["checked_dma_source_crc"],
                  first_frame=shown[0]["frame"], last_frame=shown[-1]["frame"],
                  observed_span_s=round((shown[-1]["capture_us"] - shown[0]["capture_us"]) / 1e6, 3),
                  sample_to_publication_ms=dict(zip(("p50", "p95", "max"),
                                                    np.round(np.percentile(latencies, [50, 95, 100]), 2).tolist())))
    if report["contents"]:
        report["responses"] = responses(read("phone-events.json"), shown)
    (result / "matched.json").write_text(json.dumps(shown, indent=1) + "\n")
    (result / "summary.json").write_text(json.dumps(report, indent=1) + "\n")
    gauges(source, result, shown)


def gauge_readings(run, shown):
    events = json.loads((run / "vehicle.json").read_text())
    ack = [e for e in events if e["name"] == "vehicle.spi_ack"]
    observed, rows = {}, []
    for frame in shown:
        digest = frame["sha256"]
        if digest not in observed:
            data = decode(run / frame["source"])
            assert hashlib.sha256(data).hexdigest() == digest
            observed[digest] = dials.read(data)
        needles = observed[digest]
        if any(not needles[k] or not isinstance(needles[k]["reading"], (int, float)) for k in ("kmh", "rpm")):
            continue
        last = next((x for x in reversed(ack) if x["host_us"] <= frame["capture_us"]), {})
        rows.append(dict(frame=frame["frame"], phone_seq=frame["seq"], source=frame["source"], content=frame["content"],
                         capture_us=frame["capture_us"], kmh=needles["kmh"]["reading"], rpm=needles["rpm"]["reading"],
                         speed_angle=needles["kmh"]["angle"], rpm_angle=needles["rpm"]["angle"],
                         last_ack=last.get("seq"), last_ack_kmh=last.get("speed_kmh"), last_ack_rpm=last.get("tach_rpm")))
    return rows, len(ack)


def gauges(run, dest, shown):
    rows, ack_count = gauge_readings(run, shown)
    assert rows
    with (dest / "needles.csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    stats = dict(paired=len(rows), source_count=len(set(x["phone_seq"] for x in rows)), spi_ack=ack_count,
                 moving=sum(r["kmh"] > 5 for r in rows),
                 moving_contents=dict(Counter(r["content"] for r in rows if r["kmh"] > 5)))
    for k in ("kmh", "rpm"):
        stats[k] = [min(r[k] for r in rows), max(r[k] for r in rows)]
    stats["examples"] = [min(rows, key=lambda x: x["kmh"]), max(rows, key=lambda x: x["kmh"])]
    (dest / "needles.json").write_text(json.dumps(stats, indent=2) + "\n")
