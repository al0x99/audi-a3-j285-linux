#!/usr/bin/env python3
"""Join one recorded road page to one cluster run by exact publication and SPI identities."""
import argparse
from bisect import bisect_right
import csv
import hashlib
import json
from pathlib import Path
import sys
import zlib

if __package__:
    from .timing import cadence, display, records, series
else:
    from timing import cadence, display, records, series


def require(test, message):
    if not test:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def commands(rows, events, log):
    requests = [r for r in rows if r["type"] == "vehicle" and r["action"] == "request"]
    observed = {(r["seq"], r["issued_us"]): r for r in rows
                if r["type"] == "vehicle" and r["action"] == "observation" and r["matched"]}
    delays = []
    pickup = {r["command"]: r["us"] for r in records(log, "KSS input us=")}
    stages = []
    for r in requests:
        o = observed.get((r["seq"], r["issued_us"]))
        if not o or o["target"] != r["target"]:
            continue
        matching = [e for e in events if e["seq"] == r["seq"] and r["issued_us"] <= e["host_us"] <= o["observed_us"]
                    and all(e.get(key) == value for key, value in r["target"].items())]
        issued = [e for e in matching if e["name"] == "vehicle.request"]
        ack = [e for e in matching if e["name"] == "vehicle.spi_ack"]
        if len(issued) == len(ack) == 1 and issued[0]["instance"] == ack[0]["instance"] and (
                r["issued_us"] <= issued[0]["issued_us"] <= issued[0]["host_us"] <= ack[0]["host_us"]):
            delays.append(ack[0]["host_us"] - r["issued_us"])
            if "picked_us" in ack[0]:
                a = ack[0]
                require(pickup.get(a["seq"]) == a["picked_us"], "SPI pickup and KSS log disagree")
                require(r["issued_us"] <= a["picked_us"] <= a["confirmed_us"] <= a["host_us"],
                        "Out-of-order SPI receipt")
                stages.append(dict(request_to_pick=a["picked_us"] - r["issued_us"],
                                   request_to_runner=issued[0]["host_us"] - r["issued_us"],
                                   pick_to_confirm=a["confirmed_us"] - a["picked_us"],
                                   confirm_to_ack=a["host_us"] - a["confirmed_us"],
                                   ack_to_observation=o["observed_us"] - a["host_us"]))
    result = dict(requests=len(requests), unmatched=len(requests) - len(delays), request_to_spi_ack_ms=series(delays))
    if stages:
        result["stages_ms"] = {key: series(stage[key] for stage in stages) for key in stages[0]}
    return result


def movie_evidence(run, drive, rows, shown, gauges, simultaneous, desk, movie_source=None, geometry_reference=None):
    """Track only the stationary movie. A changed marker or a moving needle cannot qualify as video."""
    deliveries = {r["seq"]: r for r in rows if r["kind"] == "movie"}
    samples = {}
    source = run / "movie-samples.csv"
    if source.is_file():
        with source.open() as stream:
            for record in csv.DictReader(stream):
                sample = {k: int(v) for k, v in record.items()}
                samples[(1 << 31) | sample["number"]] = sample
    states = [r for r in drive if r["type"] == "state"]
    stamps = [r["host_us"] for r in states]

    def parked(stamp):
        i = bisect_right(stamps, stamp) - 1
        if i < 0 or stamp - stamps[i] > 500_000:
            return False
        row = states[i]
        return (row["car"]["selector"] in ("P", "N") and row["car"]["speed_kmh"] == 0
                and row["inputs"]["brake"] >= .1)

    central, acknowledged = [], []
    require(len(deliveries) == sum(r["kind"] == "movie" for r in rows),
            "Repeated central movie sequence")
    for seq, row in deliveries.items():
        sample = samples.get(seq)
        require(seq & (1 << 31) and sample and sample["sample_us"] == row["b_us"] <= sample["ready_us"]
                and sample["jpeg_bytes"] == row["bytes"] and row["c"] == 0, "Movie source and desk stream disagree")
        center = desk.get(("desk0", seq, row["sample_us"]))
        if center:
            require(center["c"] >= center["b_us"] >= row["b_us"], "Movie acknowledgement predates the picture")
            central.append(center["c"] - row["b_us"])
            acknowledged.append((center["c"], sample["jpeg_crc32"]))
    # Count one receipt per source identity. Exclude maps, repeats and the other screens.
    acknowledged.sort()
    changed = [t for i, (t, crc) in enumerate(acknowledged) if not i or crc != acknowledged[i - 1][1]]
    film = [m for m in shown if m["content"] == "video"]
    visible, changes, previous, latencies, road = {}, 0, None, [], {}
    for m in film:
        seq = m["seq"]
        row = deliveries.get(seq)
        require(row and row["sample_us"] == m["sample_us"] and row["b_us"] <= m["csi_us"],
                "Movie marker without a matching source sample")
        if "painted_us" in m:
            road.setdefault(seq, m["painted_us"] - row["b_us"])
        if seq in visible:
            continue
        visible[seq] = m
        latencies.append(m["capture_us"] - row["b_us"])
        current = samples[seq]["tile_crc32"], m["picture_crc32"]
        if previous and current[0] != previous[0] and current[1] != previous[1]:
            changes += 1
        previous = current
    matched_gauges = [g for g in gauges if g["phone_seq"] in visible]
    speeds = [g["rpm"] for g in matched_gauges]
    result = dict(decoder_samples=len(samples), delivered=len(deliveries), marked_frames=len(film),
                distinct_sequences=len(visible), shared_sequences=len(visible.keys() & simultaneous.keys()),
                picture_roi_xyxy_inclusive=[730, 270, 1190, 528],
                distinct_picture_crc=len({m["picture_crc32"] for m in visible.values()}),
                changed_picture_and_source=changes, visible_motion=changes > 0,
                unconfirmed_stationary_source=sum(not parked(r["b_us"]) for r in deliveries.values()),
                unconfirmed_stationary_a1=sum(not parked(m["capture_us"]) for m in film),
                gauges=len(matched_gauges), rpm_range=[min(speeds), max(speeds)] if speeds else None,
                central_receipts=cadence([t for t, _ in acknowledged]),
                central_jpeg_changes=cadence(changed),
                central_unacknowledged=len(deliveries) - len(acknowledged),
                a1_source_changes=cadence([m["capture_us"] for m in visible.values()]),
                road_source_changes=cadence([deliveries[seq]["b_us"] + delay for seq, delay in road.items()]),
                sample_to_publication_ms=series(latencies), sample_to_desk_ms=series(central),
                sample_to_road_ms=series(road.values()))
    if movie_source:
        if __package__:
            from .pixels import replay_movie
        else:
            from pixels import replay_movie
        result["replay"] = replay_movie(run, movie_source, samples, film, geometry_reference)
    return result


def paired_phone(run, frames, drive, movie_source=None, geometry_reference=None):
    if __package__:
        from .pixels import gauge_readings, inspect_frames, responses
    else:
        from pixels import gauge_readings, inspect_frames, responses
    require(__debug__, "Pixel validation requires Python without -O")
    _, codes, shown, evidence = inspect_frames(run)
    markers = {(m["frame"], m["capture_us"], m["sha256"]): m for m in shown}
    first, count = {}, 0
    with (run / "phone-streams.csv").open() as stream:
        rows = [{k: v if k == "kind" else int(v) for k, v in raw.items()} for raw in csv.DictReader(stream)]
    watches = {r["c"]: r for r in rows if r["kind"] == "a1"}
    desk = {(r["kind"], r["seq"], r["sample_us"]): r for r in rows
            if r["kind"] in ("desk0", "desk3") and 0 < r["b_us"] <= r["c"]}
    phone_path = run / "phone-a1.json"
    records_by_key = {}
    if phone_path.is_file():
        archive = read(phone_path)
        require(archive["run"] == run.name and archive["clock"] == "CLOCK_MONOTONIC", "Wrong phone bus archive")
        records_by_key = {(r["frame"], r["committed_us"], r["sha256"]): r for r in archive["samples"]}
    central, road, desk_a1, skew, simultaneous = {}, {}, {}, {}, {}
    observations, frame_skew, desk_delay = [], [], []
    for row in frames:
        key = row["frame"], row["captured_us"], row["sha256"]
        marker = markers.get(key)
        observations.append(marker or dict(frame=key[0], capture_us=key[1], sha256=key[2],
                                           source=codes[key[2]][1].name, seq=None, content=None))
        watch = watches.get(row["frame"])
        if not watch:
            require(not marker, "Attributed frame without A1 observation")
            continue
        if "bus" in row:
            observed = records_by_key.get(key)
            require(observed and all(observed[k] == row["bus"][k] for k in (
                "sequence", "latch", "latch_us", "scanned_us", "crc32", "dma_verified")), "Phone bus mismatch")
        stamp = row["painted_us"]
        preview = desk.get(("desk3", row["frame"], watch["a_us"]))
        if preview:
            elapsed = preview["c"] - row["captured_us"]
            require(elapsed >= 0 and abs(elapsed - (preview["a_us"] - preview["sample_us"])) <= 2000,
                    "Inconsistent monotonic A1 browser clock")
            desk_delay.append(elapsed)
            frame_skew.append(abs(stamp - preview["c"]))
        if not marker:
            continue
        count += 1
        seq = marker["seq"]
        marker["painted_us"] = stamp
        require(watch["seq"] == seq, "Phone marker mismatch")
        first.setdefault(seq, stamp - marker["csi_us"])
        center = desk.get(("desk0", seq, watch["sample_us"]))
        if preview:
            desk_a1.setdefault(seq, preview["c"] - row["captured_us"])
        if center and preview:
            simultaneous.setdefault(seq, abs(stamp - preview["c"]))
        if center and seq not in central:
            # The central receipt exposes a duration since the sample and a host monotonic receipt time.
            # Only transfer that duration across clocks for the same (sequence, sample_us) pair.
            central[seq] = center["a_us"] - center["sample_us"]
            road[seq] = central[seq] + stamp - center["c"]
            require(min(central[seq], road[seq]) >= 0, "Negative end-to-end delay")
            skew[seq] = abs(stamp - center["c"])
    require(not first or min(first.values()) >= 0, "Invalid CSI-to-browser delay")
    gauges, _ = gauge_readings(run, observations)
    evidence["unmatched"] = len(evidence["unmatched"])
    evidence["responses"] = responses(read(run / "phone-events.json"), shown) if shown else []
    result = dict(evidence=evidence, marked_paints=count, distinct_sequences=len(first),
                  csi_to_first_paint_ms=series(first.values()),
                  central_pairs=len(central), desk_a1_pairs=len(desk_a1), all_three_pairs=len(simultaneous),
                  paired_sample_to_central_ack_ms=series(central.values()), paired_sample_to_road_ms=series(road.values()),
                  paired_absolute_skew_ms=series(skew.values()), desk_a1_to_road_skew_ms=series(simultaneous.values()),
                  publication_to_desk_a1_ack_ms=series(desk_a1.values()))
    result["shared_a1"] = dict(frames=len(frame_skew), skew_ms=series(frame_skew),
                               publication_to_desk_ack_ms=series(desk_delay))
    result["needles"] = dict(readings=len(gauges), moving=sum(g["kmh"] > 5 for g in gauges),
                             moving_with_phone=sum(g["kmh"] > 5 and g["phone_seq"] is not None for g in gauges))
    if movie_source or (run / "movie-samples.csv").is_file() or any(r["kind"] == "movie" for r in rows):
        result["movie"] = movie_evidence(run, drive, rows, shown, gauges, simultaneous, desk,
                                         movie_source, geometry_reference)
    if gauges:
        for key in ("kmh", "rpm"):
            result["needles"][key] = [min(g[key] for g in gauges), max(g[key] for g in gauges)]
    lo, hi = frames[0]["painted_us"], frames[-1]["painted_us"]
    result["window_seconds"] = round((hi - lo) / 1e6, 6)
    for kind in ("desk0", "desk3"):
        receipts = [r for r in rows if r["kind"] == kind and 0 < r["b_us"] <= r["c"] and lo <= r["c"] <= hi]
        result[kind] = dict(acks=cadence([r["c"] for r in receipts]),
                            over_window_hz=round(len(receipts) * 1e6 / (hi - lo), 3),
                            sample_to_ack_ms=series(r["a_us"] - r["sample_us"] for r in receipts),
                            dispatch_to_ack_ms=series(r["c"] - r["b_us"] for r in receipts))
    return result


def verify_bus(run, frames, published):
    """Recheck the raw bytes and the latch identities recorded independently by BusRecorder."""
    require(read(run / "recording.json").get("live_bus") is True, "Missing A1 bus recording")
    files = {int(p.name.split("-")[1].split(".")[0]): p
             for glob in ("live-*.bgrx", "live-*.bgrx.zlib") for p in run.glob(glob)}
    by_sha = {sha: files[frame] for frame, _, sha in published if frame in files}
    checksums = {}
    previous = (0, 0)
    verified = 0
    for row in frames:
        meta, sha = row["bus"], row["sha256"]
        record = published[row["frame"], row["captured_us"], sha]
        identity = meta["attachment"], meta["sequence"]
        require(identity > previous and meta["sequence"] > 0, "Bus sequence repeated or out of order")
        previous = identity
        require(all(meta[k] == record[k] for k in ("latch", "latch_us", "scanned_us")) and meta["latch"] > 0
                and 0 < meta["latch_us"] <= meta["scanned_us"] <= meta["committed_us"] == row["captured_us"],
                f"Bus latch mismatch at {identity}")
        if sha not in checksums:
            path = by_sha[sha]
            raw = zlib.decompress(path.read_bytes()) if path.suffix == ".zlib" else path.read_bytes()
            require(len(raw) == 1920 * 720 * 4 and hashlib.sha256(raw).hexdigest() == sha, f"Bad raster: {path}")
            checksums[sha] = zlib.crc32(raw)
        require(meta["crc32"] == checksums[sha], f"Bus CRC mismatch at {identity}")
        if meta["proven"]:
            require(meta["target_crc"] == meta["scan_crc"] == meta["crc32"] and meta["dma_pages"] == 1350,
                    f"DMA proof mismatch at {identity}")
        valid = bool(meta["proven"] and not meta["pending"] and not meta["resets"])
        require(valid == meta["dma_verified"], f"Wrong DMA proof flag at {identity}")
        verified += valid
    return dict(raw_hashes=len(checksums), crc_checked=len(frames), dma_verified=verified,
                latch_to_paint_ms=series(f["painted_us"] - f["bus"]["latch_us"] for f in frames))


def join(run, drive, require_rtx=False, phone=False, movie_source=None, geometry_reference=None):
    rows = [json.loads(line) for line in (drive / "drive.jsonl").read_text().splitlines()]
    require(rows and rows[0]["type"] == "start" and rows[0].get("offline") is False
            and rows[-1]["type"] == "end", "Expected a complete live drive")
    links = {r["run"] for r in rows if r["type"] == "link" and r["run"]}
    require(links == {run.name}, "Drive and run do not match")
    frames = [r for r in rows if r["type"] == "frame"]
    require(len(frames) >= 2, "Insufficient browser paint acknowledgements")
    transport = rows[0].get("transport", "file")
    require(transport in ("file", "bus") and all(r.get("transport", "file") == transport for r in frames),
            "Mixed or unsupported drive transports")
    log = (run / "qemu.log").read_text(errors="replace")
    args = read(run / "experiment.json")["args"]
    gpu = (args.get("raster") == "cuda" and "APL CUDA raster on NVIDIA GeForce RTX 5090" in log
           and "APL CUDA raster off" not in log)
    require(gpu or not require_rtx, "No continuous RTX 5090 raster evidence for this drive")
    require(not geometry_reference or gpu and movie_source,
            "--geometry-reference requires a verified RTX capture and --movie-source")
    plane = read(run / "plane-confirmations.json")
    require(plane["run"] == run.name, "Wrong plane archive")
    confirmed = {(r["state"]["frame"], r["monotonic_us"], r["sha256"]) for r in plane["samples"]
                 if r["state"]["mode"] == "pixels" and r["state"]["planeEnables"] == ["A1"]
                 and not r["state"].get("blockedMask")}
    published = {(r["frame"], r["monotonic_us"], r["sha256"]): r
                 for r in read(run / "published.json") if r["plane"] == "A1"}
    seen = set()
    for frame in frames:
        key = frame["frame"], frame["captured_us"], frame["sha256"]
        require(key in confirmed and key in published and frame["origin"] == published[key]["category"],
                f"Unverified A1 paint for frame {key[0]}")
        require(key not in seen and frame["captured_us"] <= frame["painted_us"] <= frame["us"],
                f"Repeated paint or invalid timestamps for frame {key[0]}")
        seen.add(key)
    lo, hi = frames[0]["captured_us"], frames[-1]["captured_us"]
    presents = [r for r in records(log, "APL present us=") if r["draws"] and lo <= r["us"] <= hi]
    require(len(presents) >= 2, "No drawn A1 timeline overlapping this drive")
    result = dict(run=run.name, drive=drive.name, transport=transport, rtx5090=gpu, raster_check=args.get("raster_check"),
                  source=sorted(set(r["origin"] for r in frames)), capture_ms=args.get("capture_ms"),
                  drawn=cadence([p["us"] for p in presents]),
                  rgb_changes=presents[-1]["changes"] - presents[0]["changes"],
                  published=cadence([t for _, t, _ in published if lo <= t <= hi]),
                  browser=cadence([f["painted_us"] for f in frames]),
                  distinct_hashes=len({r["sha256"] for r in frames}),
                  paints_with_tiles=sum(r["tiles"] > 0 for r in frames),
                  capture_to_paint_ms=series(r["painted_us"] - r["captured_us"] for r in frames),
                  controls=commands(rows, read(run / "vehicle.json"), log))
    if transport == "bus":
        result["bus"] = verify_bus(run, frames, published)
        profile, _ = display(run, log, 0, run.name, window=(lo, hi))
        result["render"] = {k: profile[k] for k in ("rcs", "gaps", "longest_gap")}
        scene = [r["fps"] for r in rows if r["type"] == "page" and lo <= r["us"] <= hi]
        if scene:
            result["road_scene_in_window_hz"] = dict(n=len(scene), minimum=min(scene), maximum=max(scene))
        result["changed_per_s"] = round(sum(f["tiles"] > 0 for f in frames[1:]) * 1e6 / (hi - lo), 3)
    if phone or movie_source:
        result["phone"] = paired_phone(run, frames, rows, movie_source, geometry_reference)
    return result


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("drive", type=Path)
    parser.add_argument("--require-rtx", action="store_true")
    parser.add_argument("--phone", action="store_true", help="Recover and validate CSI markers and both needles")
    parser.add_argument("--movie-source", type=Path, help="Replay a local clip and compare numbered A1 windows exactly")
    parser.add_argument("--geometry-reference", type=Path,
                        help="RTX only. Borrow a reference cost trace if both 16-word matrices match")
    try:
        options = parser.parse_args()
        result = join(**vars(options))
        print(json.dumps(result, indent=2))
        if options.movie_source:
            require(result["phone"]["movie"]["replay"]["verified"], "Movie does not reproduce the A1 windows")
    except (OSError, ValueError, KeyError, EOFError) as error:
        raise SystemExit(f"Join rejected: {error}")
