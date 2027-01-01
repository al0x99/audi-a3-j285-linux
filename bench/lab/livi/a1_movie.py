"""Trace one parked, locally decoded LIVI Main movie into independent J285 A1 pixels."""
import json
import re
import time

import numpy as np

from lab import plane_movie, sampling
from . import evidence, session, verify_frames as vf, z30_a1
from .build import REV, RUNTIME, digest, require

PLAN = dict(screen="main", compositor="weston", clip="Zaffiro30", frames=720, rate=30,
            source="SIMULATED", renderer="LIVI NATIVE", iphone=False, second_phone_stream=False)
CLIP = "/tmp/audio/Videos/Zaffiro30.mp4"


def history(path):
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    # The producer may be appending its last row right now.
    return [json.loads(line) for line in data.split(b"\n")[:-1]]


def ready(root, now_us):
    samples = [r for r in history(root / "fpk-samples.jsonl") if r["host_us"] <= now_us]
    updates = [r for r in history(root / "mmi-peer.jsonl") if r["event"] == "id2" and r["host_us"] <= now_us]
    if not samples or not updates:
        return None
    status, display = samples[-1], updates[-1]
    packet = bytes.fromhex(display["value"])
    if (status["ready"] and all(status[name]["ack"] and status[name]["sync"]
                                and status[name]["display"] and status[name]["display"]["context"] == 16
                                for name in ("J285", "P3853"))
            and len(packet) == 8 and packet[:3] == b"\x03\x10\x08" and packet[6] & 2
            and all(0 <= now_us - row["host_us"] <= 2_500_000 for row in (status, display))):
        return dict(fpk=status, id2=display, checked_us=now_us)


def start(process, root, row):
    """Use a real Navi acknowledgement as a trigger. Never feed an alternate movie on timeout."""
    deadline = time.monotonic() + 61
    while time.monotonic() < deadline and process.poll() is None:
        context = ready(root, time.monotonic_ns() // 1000)
        if not context:
            time.sleep(.08)
            continue
        require(session.inspect(row) and row["a1_run"] == root.name, "Wrong Main capture session")
        context["requested_ns"] = time.monotonic_ns()
        # A one-shot VIEW session accepts only check, media, check without extra commands.
        request = {"op": "media"} if row.get("view") else {"op": "media", "action": "play"}
        context["response"] = session.ask(request, row, timeout=18)
        context["completed_ns"] = time.monotonic_ns()
        return context
    raise RuntimeError("No current Navi acknowledgement during the movie start window")


def parked(feed):
    for i, row in enumerate(feed, 1):
        car, values = row["vehicle"], row["values"]
        gear = "Vehicle.Powertrain.Transmission."
        require(row["scenario"] == "park" and row["source"] == "SIMULATED" and row["seq"] == i
                and car["selector"] == "P" and car["gear"] == car["speed_kmh"] == values["Vehicle.Speed"] == 0
                and values["Vehicle.IsMoving"] is False and values[gear+"SelectedGear"] == 126
                and values[gear+"IsParkLockEngaged"] is True and values["Vehicle.Chassis.ParkingBrake.IsEngaged"] is True,
                f"Unparked movie source at row {i}")
    require(feed, "No vehicle trace")
    return dict(rows=len(feed), rpm_min=min(r["vehicle"]["tach_rpm"] for r in feed),
                rpm_max=max(r["vehicle"]["tach_rpm"] for r in feed))


def validate_start(root, out, data):
    trigger = session.file_json(out / "movie-start.json")
    require("error" not in trigger, "Movie start failed")
    current = ready(root, trigger["checked_us"])
    require(current and all(trigger[k] == current[k] for k in current), "Unverified navigation trigger")
    reply = dict(trigger["response"])
    events = list(evidence.rows(data / "events.jsonl"))
    require(reply.pop("ok") is True and reply in events and reply["event"] == "media"
            and reply["action"] == "play" and reply["playing"] and reply["source"] == "DISK"
            and reply["kind"] == "video" and reply["uri"] == CLIP and reply["track"] == PLAN["clip"]
            and reply["duration_ms"] == 24000 and reply["video_id"] is not None
            and trigger["checked_us"] * 1000 <= trigger["requested_ns"] <= reply["ns"] <= trigger["completed_ns"],
            "Unconfirmed LIVI native playback")
    vehicle = session.file_json(root / "vehicle.json")
    if "view_once" in session.file_json(out / "plan.json"):
        from . import view_park
        trace = session.file_json(out / "view.json")
        # Independently bind the sole parked gesture to the movie before accepting pixels.
        view_park.spi(root / "qemu.log", trace["request"], trace["ack_state"], vehicle)
        require(trigger["completed_ns"] <= trace["held"]["hold_us"] * 1000
                and trace["request"]["host_us"] < trace["release"]["confirmed_us"],
                "Unconfirmed parked movie transition")
    else:
        require(not vehicle, "Unexpected J285 driving input")
    return trigger["requested_ns"], events[0]


def source(root, out):
    src = session.file_json(out / "source.json")
    plan = session.file_json(out / "plan.json")
    require(src["a1"] == root.name == plan["run"] and plan["main_video"] == PLAN
            and re.fullmatch(r"\d{8}T\d{12}Z", src["run"]), "Wrong movie run")
    folder = session.SESSIONS / src["run"]
    data = folder / "data"
    meta = session.file_json(folder / "manifest.json")
    require(str(data) == src["data"] and meta["run"] == src["run"] and meta["revision"] == REV
            and meta["image"] == RUNTIME and meta["external_network"] is False
            and meta["a1_cell"] == plan["cell"] and meta["a1_run"] == root.name
            and meta["record"] and meta["wayland_video"] and "road_run" not in meta,
            "Incorrect isolated movie manifest")
    fixture = session.file_json(data / "input.json")
    require(fixture["source"] == CLIP and fixture["file"] == "Zaffiro30.mp4"
            and digest(data / "Zaffiro30.mp4") == fixture["sha256"]
            and fixture["streams"][0]["nb_frames"] == "720" and fixture["streams"][0]["codec_name"] == "h264"
            and digest(data / "capture.log") == digest(out / "capture.log"), "Altered movie or producer log")
    request, scene = validate_start(root, out, data)
    start, headers, totals = vf.producer(out / "capture.log")
    require(totals and totals["published"] == len(headers) > 0
            and scene["event"] == "windows" and start["window"] == scene["x11_weston"]
            and start["surface"] == scene["wayland"]["LIVI"]["surface"] != scene["wayland"]["Cluster"]["surface"]
            and start["screen"] == "main" and start["clip"] == PLAN["clip"], "No unique Main surface")
    feed = list(evidence.rows(data / "feed.jsonl"))
    states = parked(feed)
    sent = {}
    last_id = -1
    for item in evidence.rows(data / "frames.jsonl"):
        seq = item.get("bridge_seq")
        if seq is None:
            continue
        index = item["video_id"]
        key = (seq, item["sample_ns"], 1280, 720, item["sha256"])
        require(seq == len(sent)+1 and headers.get(seq) == key and item["sample_ns"] >= request
                and item["screen"] == "main" and item["capture"] == "weston"
                and item["surface"] == start["surface"] and (item["width"], item["height"]) == (1280, 720)
                and type(index) is int and last_id < index < PLAN["frames"], "Invalid movie capture link")
        sent[seq] = item
        last_id = index
    require(len(sent) == len(headers) and feed[0]["sample_ns"] <= sent[1]["sample_ns"]
            and feed[-1]["sample_ns"] >= sent[len(sent)]["sample_ns"], "Incomplete Main or Park trace")
    return sent, dict(session=src["run"], clip_sha256=fixture["sha256"], vehicle=states, producer=totals,
                      hashes={k: digest(data / k) for k in ("frames.jsonl", "events.jsonl", "feed.jsonl", "input.json")})


def projected_checks(root, sent, offers, samples):
    """Match the current run's CSI raster, GPU sampling and decoded A1 word independently."""
    grid, projection = vf.sampling_grid(root)
    by_id = vf.unique(offers, lambda x: x["video_id"], "CSI movie packet")
    chain = []
    for sample in samples:
        if not sample.get("end_to_end") or sample.get("source") != "LIVI NATIVE":
            continue
        frame = sent[sample["frameId"]]
        offer = by_id[sample["video_id"]]
        require(sample["source_pixels_checked"] and sample["mono_ns"] == frame["sample_ns"] == offer["mono_ns"]
                and sample["frameId"] == offer["frameId"] and frame["sha256"] == offer["source_sha256"]
                and tuple(offer["xywh"]) in (vf.CLASSIC, *vf.COMPACT.values()), "Broken Main, CSI or A1 binding")
        box = tuple(offer["xywh"])
        coords = grid[vf.crop(box, vf.UNION)]
        require(coords.shape == (box[3], box[2], 2), "Unexpected Main movie rectangle")
        a1 = vf.bitmap(root, sample["a1_file"], sample["a1_sha256"], sample["a1_crc32"])
        csi = vf.bitmap(root, f'csi-{offer["video_id"]:04}', offer["csi_sha256"], offer["csi_crc32"])
        raster = csi.view(np.uint8).reshape(720, 1920, 4)[:, :, :3]
        expected = sampling.quantize(sampling.filtered(raster, coords)[0], True)
        seen = z30_a1.read_id(a1, box=box)
        different = int(np.count_nonzero(np.any(
            expected != a1.view(np.uint8).reshape(720, 1920, 4)[vf.crop(box)][:, :, :3], axis=2)))
        chain.append(dict(main_seq=frame["seq"], movie_id=frame["video_id"], source_ns=frame["sample_ns"],
                          bridge_seq=sample["frameId"], csi_id=sample["video_id"], dma=sample["dma_frame"],
                          latch=sample["latch"], a1=sample["frame"], a1_read_id=seen,
                          sample_us=sample["sample_us"], from_main_us=sample["source_to_sample_us"],
                          pixels=box[2]*box[3], different_pixels=different,
                          exact=different == 0 and seen == frame["video_id"]))
    return projection["pipeline"], chain


def verify(root, out, offers, samples, write, *, origin_us):
    sent, proof = source(root, out)
    pipeline, chain = projected_checks(root, sent, offers, samples)
    # Repeated samples do not increase the observed frame rate.
    first = {}
    for entry in chain:
        if entry["exact"]:
            first.setdefault(entry["movie_id"], entry)
    actual = list(first.values())
    gaps = [b["sample_us"] - a["sample_us"] for a, b in zip(actual, actual[1:])]
    before = after = False
    if actual:
        maps = [x["sample_us"] for x in samples if x.get("source") == "OPEN-MAP" and x["chain"] == "full"]
        before = any(t < actual[0]["sample_us"] for t in maps)
        after = any(t > actual[-1]["sample_us"] for t in maps)
    distinct = len(actual)
    proof.update(pipeline=pipeline, plan=PLAN, verified=distinct, expected=PLAN["frames"],
                 missing=PLAN["frames"]-distinct, movie_changes_per_second=distinct / 24,
                 csi_ids=len({r["frameId"] for r in offers if r.get("source") == "LIVI NATIVE"}),
                 a1_candidates=len(chain), pixels=sum(r["pixels"] for r in chain),
                 different_pixels=sum(r["different_pixels"] for r in chain),
                 source_to_first_a1_sample_us=vf.distribution([r["from_main_us"] for r in actual]),
                 a1_gap_us=vf.distribution(gaps), over_100_ms=sum(x > 100000 for x in gaps),
                 map_before=before, map_after=after,
                 ok=distinct > 1 and all(r["exact"] for r in chain)
                 and all(b["movie_id"] >= a["movie_id"] for a, b in zip(chain, chain[1:])))
    if "view_once" in session.file_json(out / "plan.json"):
        trace = session.file_json(out / "view.json")
        start = trace["release"]["confirmed_us"]
        end = trace["held"]["hold_us"]
        regions = {r["video_id"]: tuple(r["xywh"]) for r in offers if r["source"] == vf.EXTERNAL}
        classic = [r for r in chain if regions[r["csi_id"]] == vf.CLASSIC]
        compact = [r for r in chain if regions[r["csi_id"]] in vf.COMPACT.values()]
        sides = {}
        for name, entries in (("classic", classic), ("compact", compact)):
            ids = {r["movie_id"] for r in entries if r["exact"]}
            sides[name] = dict(ids=sorted(ids), count=len(ids), latches=len({r["latch"] for r in entries}),
                               pixels=sum(r["pixels"] for r in entries))
        proof["view"] = sides
        early = {r["movie_id"] for r in classic if origin_us + r["sample_us"] <= end}
        late = {r["movie_id"] for r in compact if r["source_ns"] > start * 1000}
        proof["ok"] = (proof["ok"] and all(s["count"] > 1 and s["latches"] > 1 for s in sides.values())
                       and len(early) > 1 and len(late) > 1
                       and all(origin_us + r["sample_us"] > start for r in compact)
                       and max(sides["classic"]["ids"]) < min(sides["compact"]["ids"]))
    record = out / "movie-proof.json"
    detail = dict(proof, observations=chain)
    if write:
        with record.open("xb") as stream:
            stream.write(session.encode(detail))
    else:
        require(session.file_json(record) == detail, "Main movie replay mismatch")
    return proof


def export(root, out, proof, passed):
    """Align Main and A1 by their actual monotonic timestamps, preserving gaps and repetitions."""
    data = session.SESSIONS / proof["session"] / "data"
    main = [r for r in evidence.rows(data / "frames.jsonl") if r["screen"] == "main"]
    end = list(evidence.rows(data / "events.jsonl"))[-1]
    require(end["event"] == "shutdown", "No closed movie session")
    pubs, files = plane_movie.publications(root)
    changes = []
    for item in pubs:
        if not changes or changes[-1]["sha256"] != item["sha256"]:
            changes.append(dict(seq=item["frame"], sample_ns=item["host_us"]*1000, sha256=item["sha256"]))
    require(main and len(changes) > 1, "Missing A1 or Main")
    origin = dict(run=root.name, livi=proof["session"], passed=passed, classification="HYBRID",
                  source="ORIGINAL AUDI + LIVI NATIVE + SIMULATED", iphone=False, p3853=False,
                  published_sha256=digest(root / "published.json"), main_log_sha256=digest(data / "frames.jsonl"),
                  movie_proof_sha256=digest(out / "movie-proof.json"))
    a1 = dict(origin=origin, files=files, until_us=min(end["ns"]//1000, pubs[-1]["host_us"]))
    return evidence.movie(data, {"a1": changes, "main": main}, 1920, a1=a1)
