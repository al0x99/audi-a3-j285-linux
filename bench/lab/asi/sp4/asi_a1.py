#!/usr/bin/env python3
"""Verify the synthetic ASI player on a closed SW0088 A1 recording, fully offline.

Use the existing media audit for session ownership, CSI DMA, GTF consumers,
swap completion and actual A1 latches. Do not select a source by pixel score.
Measure RGB only, preserving the raw BGRX digests and ignoring its X padding.
"""
import argparse
from functools import lru_cache
import gzip
import json
import os
from pathlib import Path
import re
import struct

import numpy as np
from PIL import Image

from asi_frames import PLAYER, SIZE, digest, playback, read, require
from asi_proof import QA
from mmi_web import index_files
from bench import LINUX, RUNS, save, sha256
import media_proof as media
import mmi_j285_fpk as fpk
import retention
import sync
import transition
import video_audit as va

REFERENCE = QA / "A946"
LAYOUT = {
    1: {"body": media.BODY, "title": (725, 240, 1110, 302), "credits": (725, 389, 1180, 486)},
    2: {"body": (540, 220, 1375, 580), "title": (550, 240, 935, 302),
        "credits": (550, 389, 1005, 486), "cover": (1080, 225, 1370, 515)},
}
BASE = {1: ("03-marea-small", "04-tetti-small"), 2: ("02-marea-paused", "05-tetti")}


def pixels(raw):
    return np.frombuffer(raw, np.uint8).reshape(720, 1920, 4)[:, :, 2::-1]


def crop(rgb, box):
    x, y, r, b = box
    return rgb[y:b, x:r]


def project(rgb, box):
    """Same fixed bilinear model as lab/media_proof.py, L083 calibration, no fit on ASI."""
    x, y, r, b = box
    halo = rgb[y:b+1, x-1:r].astype(np.float64)
    u = np.arange(x, r)[None, :, None] / 6000
    v = np.arange(y, b)[:, None, None] / 6150
    h = (1 - u) * halo[:, 1:] + u * halo[:, :-1]
    return np.rint((1 - v) * h[:-1] + v * h[1:]).astype(np.int16)


@lru_cache(maxsize=4)
def reference(view, track):
    name = BASE[view][track]
    doc = read(REFERENCE / (name + ".json"))
    image = Image.open(REFERENCE / (name + ".png"))
    raw = image.tobytes("raw", "BGRX")
    require(digest(raw) == doc["cluster"]["video_sha256"], "Invalid reference")
    return pixels(raw), doc["phone"]["track"]


def annotation(raw):
    rgb = bytes(b for i, b in enumerate(raw[:2000]) if i % 4 != 3)
    length, = struct.unpack_from("<H", rgb, 8)
    v2 = rgb[11:11 + length].decode("ascii")
    require(v2.startswith("V2-") and v2.endswith("|"), "Invalid HMI V2")
    parts = v2.split("|")[1].split("-")
    return v2, int(parts[4]), int(parts[5])


def bands(root, wanted):
    result = {}
    with gzip.open(root / "cluster-bands.rgbx.gz", "rb") as stream:
        while tag := stream.read(4):
            n, = struct.unpack("<I", tag)
            raw = stream.read(va.BAND)
            if n in wanted:
                result[n] = raw
    require(result.keys() == wanted, "Missing control data")
    return result


def compare(source, image, bc, view, track):
    expected, _ = reference(view, track)
    wrong, _ = reference(view, 1-track)
    metrics = {}
    for part, box in LAYOUT[view].items():
        a = crop(image, box).astype(np.int16)
        p = project(source, box)
        error = np.abs(p - a)
        item = dict(max_error=int(error.max()), errors=int((error > 1).any(axis=2).sum()),
                    predicted_nonblack=int(p.any(axis=2).sum()), pixels=int(a.shape[0]*a.shape[1]))
        if part != "body":
            require(np.array_equal(crop(source, box), crop(expected, box)), f"{part} differs from phone reference")
            item.update(sha256=digest(crop(source, box).tobytes()),
                        other_track_errors=int((np.abs(project(wrong, box) - a) > 1).any(axis=2).sum()),
                        bc_errors=int((np.abs(crop(bc, box).astype(np.int16)-p) > 1).any(axis=2).sum()))
        metrics[part] = item
    return metrics


def lines(path):
    return [json.loads(row) for row in path.read_bytes().splitlines()]


def inputs(root, out, report, control=False):
    variant = read(out / "variant.json")
    closed, receiver = read(out / "closed.json"), read(out / "receiver.json")
    browser = read(root / "browser.json")
    require(variant["run"] == root.name == closed["run"] and closed["closed"] and not closed["error"]
            and closed["phase"] == "complete" and closed["status"] == (1 if control else 0)
            and variant["phone"] == "SIMULATED" and variant["video"] == "HYBRID"
            and not browser["running"] and receiver["instance"] == browser["instance"] == report["session"]["instance"],
            "Incomplete session or wrong receiver")
    modules = read(out / "hmi-modules.json")
    require(not receiver["module_errors"] and modules == read(REFERENCE / "hmi-modules.json")
            and any(k.startswith("/asi-fpk-fpk-") for k in modules), "Incomplete HMI modules")
    with (LINUX / "assets/display.cpio").open("rb") as stream:
        files = index_files(stream)
        for path, checksum in modules.items():
            offset, size = files[path]
            require(digest(os.pread(stream.fileno(), size, offset)) == checksum, "Module differs from P3853")
    for when in ("before", "during", "after"):
        guest = read(out / f"guest-{when}.json")
        require(guest["type"] == "SPI" and guest["source"] == "EMPTY" and guest["trackData"] == ["no track"]
                and not guest["devices"] and not guest["callState"], "Unexpected native device or content")
        require(guest["select_status"] == 200 if when == "before" else guest["group"] == guest["active"],
                "Inactive SPI group")
    provider = lines(out / "provider.jsonl")
    wire = receiver["wire"]
    for row in wire:
        require(row["status"] == 200 and any(r["event"] == "stock.reply" and r["status"] == 200
                and r["empty"] and r["subscribed"] and r["id"] == row["id"] and "/" + r["resource"] == row["path"]
                and r["host_us"] <= row["host_us"] for r in provider), "Unbound content subscription")
    log = lines(out / "sequence.jsonl")
    stage = [r for r in log if r["event"] == "request_lab_stage"]
    reply = out / "stage-reply.json"
    require(not stage and not reply.exists() and not (out / "stage-request.json").exists(),
            "Evidence of an HMI size command instead of the vehicle VIEW input")
    resources = read(out / "resources.json")
    peak = max(r["rss_bytes"] for r in resources)
    require(peak < 10 << 30 and all(set(r["listeners"]) <= {"127.0.0.1"}
            and len(r["guests"]) == len(set(r["guests"])) <= 3 for r in resources), "Resource limit")
    report.update(variant=variant, stage=None, modules=modules, http=receiver["http"],
                  console_errors=browser["http"].get("console_errors", 0), max_rss_bytes=peak,
                  gestures=[r["name"] for r in provider if r["event"] == "finger"],
                  menus=[r["name"] for r in log if r["event"] == "menu"],
                  view_commands=[r for r in log if r["event"] in ("view", "neutral")])
    commands = report["view_commands"]
    require([e["event"] for e in commands] == ["view", "neutral"], "Missing VIEW or release request")
    controls = read(root / "vehicle.json")
    require(len(controls) == 4, "Expected VIEW press and release only")
    for i, event in enumerate(commands):
        request, ack = controls[i*2:i*2 + 2]
        require(request["name"] == "vehicle.request" and ack["name"] == "vehicle.spi_ack"
                and request["issued_us"] <= event["host_us"] <= request["host_us"] <= ack["host_us"]
                and all(r["instance"] == event["instance"] and r["seq"] == event["seq"]
                        and r["speed_kmh"] == r["tach_rpm"] == 0 and r.get("key") == ("view" if not i else None)
                        for r in (request, ack)), "Unacknowledged vehicle input")
    return receiver, provider


def handset(receiver, provider, capture_us, observed_us, track, view):
    def latest(rows, key, value):
        return next(r for r in reversed(rows) if r[key] == value and r["host_us"] <= capture_us)

    device = latest(receiver["wire"], "path", "/devices")
    require(device["data"] == [dict(name="Telefono di prova", activeTechnology="LabPhone")], "Wrong device")
    change = latest(provider, "event", "phone.changed")
    message = latest(receiver["wire"], "path", "/trackData")
    item, = message["data"]
    index = track["index"]
    require(change["title"] == track["title"] and change["track"] == index
            and all(item[k] == track[k] for k in ("title", "album", "artist"))
            and item["duration"] == track["duration_s"] and item["coverURL"].endswith(f"/images/asi/{index}.png")
            and receiver["http"][f"/images/asi/{index}.png 200 -"] > 0, "Inconsistent phone metadata")
    matching = [e for e in receiver["events"] if e["label"] == "dom" and e["screen"] == "Screen:" + PLAYER
                and e["host_us"] <= observed_us and all(track[k] in e["text"] for k in ("title", "artist", "album"))
                and (view != 2 or e.get("cover") == item["coverURL"] and e.get("width", 0) > 0)]
    require(matching, "No corroborating player DOM")
    return dict(device=device, change=change, message=message, dom=matching[-1])


def targets(out):
    pauses = ("audio", "first", "second")
    if not read(out / "variant.json").get("covers_only"):
        pauses += ("paused", "return", "first-paused")
    for suffix in pauses:
        paths = sorted(out.glob(f"??-{suffix}.json"))
        require(paths and (len(paths) == 1 or suffix == "audio"), f"Ambiguous pause: {suffix}")
        # A timed-out Audio attempt is recorded before the next BC/Audio cycle.
        # Only the last attempt precedes the handset sequence.
        path = paths[-1]
        row = read(path)
        view = row["fpk"]["P3853"]["display"]["view"]
        for side in ("P3853", "J285"):
            status = row["fpk"][side]
            display = status["display"]
            require(status["ack"] and status["sync"] and (display["state"], display["context"], display["focus"])
                    == (3, 32, 8) and (view != 2 or display["view"] == 2), "Missing paired Audio sample")
        require(row["cluster"]["header"]["video_screen"] == PLAYER and row["browser"]["active"] == "Audio"
                and row["current"]["header"]["plane"] == "A1" and row["current"]["header"]["category"] == "HYBRID",
                "Not an ASI player sample")
        yield path.stem, row, view


def select(row, groups, owners, origin):
    """Use the capture ID at each pre-planned pause. Select BEFORE comparing any pixel."""
    current, csi = (row[k]["header"] for k in ("current", "cluster"))
    candidates = [(owner, groups[latch][0]) for latch, owner in owners.items()
                  if owner["capture"] == csi["video_capture"] and
                  groups[latch][0]["published_us"] + origin <= current["monotonic_us"]]
    require(candidates, f"No A1 ownership for BrowserFpk capture {csi['video_capture']}")
    owner, first = candidates[0]
    prior = groups.get(first["latch"] - 1)
    age = first["published_us"] - owner["capture_us"]
    edge = (prior and 0 < age <= va.AGE and owner["previous_swap_us"] is not None
            and owner["previous_swap_us"] < owner["wrapper_us"])
    require(edge, "First ASI publication lacks an adjacent swap")
    observed = current["monotonic_us"] - origin
    held = max((pub for _, initial in candidates for pub in groups[initial["latch"]]
                if pub["metadata_us"] <= observed), key=lambda pub: pub["metadata_us"])
    require(observed - held["metadata_us"] <= va.AGE, "Stale paused player")
    return dict(owner=owner, publication=first, prior=prior[-1], held=held,
                capture_to_publication_us=age, adjacent_swap=True, eligible_latches=len(candidates))


def verify_case(item, name, row, view, out, data, reader, receiver, provider, rasters, planes):
    owner, pub = item["owner"], item["publication"]
    csi, current = (row[k]["header"] for k in ("cluster", "current"))
    require(digest(data) == owner["band_sha256"] and csi["video_sha256"] == owner["source_sha256"]
            and csi["instance"] == receiver["instance"], "Wrong source")
    v2, layout, focus = annotation(data)
    mask, dm, hmi = reader.decode(data)
    require(mask == 6 and dm[0] == owner["dm"] and hmi[0] == owner["hmi"]
            and hmi[1][3:].decode("ascii") == v2 and layout == view and focus == 2
            and v2.split("|")[1].split("-")[:4] == ["32", "0", "1", "32"], "Audio V2 or counter mismatch")
    track = row["phone"]["track"]
    require(not track["playing"], "Only pre-planned pauses are verified")
    provenance = handset(receiver, provider, csi["video_host_us"], row["host_us"], track, view)
    raw = va.pixels_for(rasters, owner["source_sha256"])
    plane = va.pixels_for(planes, pub["sha256"])
    bc = va.pixels_for(planes, owner["bc"]["sha256"])
    source, output = pixels(raw), pixels(plane)
    held = pixels(va.pixels_for(planes, item["held"]["sha256"]))
    for part, rgb in (("current", held), ("cluster", source)):
        path = out / f"{name}-{part}.png"
        require(np.array_equal(np.asarray(Image.open(path)), rgb), f"Live {part} differs from archive at {name}")
    require(current["sha256"] == item["held"]["sha256"], "Live digest differs from held frame")
    body = LAYOUT[view]["body"]
    require(np.array_equal(crop(output, body), crop(held, body)), "Player changed during pause")
    y, x = np.nonzero((held != output).any(axis=2))
    item["outside_player_diff"] = dict(pixels=len(y), bounds=(
        [int(x.min()), int(y.min()), int(x.max()+1), int(y.max()+1)] if len(y) else None))
    prior = pixels(va.pixels_for(planes, item["prior"]["sha256"]))
    delta = np.abs(crop(prior, body).astype(np.int16) - crop(output, body))
    item["changed_from_previous"] = int((delta > 1).any(axis=2).sum())
    require(item["changed_from_previous"] > 0, "Previous latch already showed the same player")
    metrics = compare(source, output, pixels(bc), view, track["index"])
    require(all(v["errors"] == 0 and v["predicted_nonblack"] > 0 for v in metrics.values()),
            f"{name}: A1 differs from CSI")
    require(all(v["other_track_errors"] > 1000 and v["bc_errors"] > 1000
                for k, v in metrics.items() if k != "body"), "Indistinguishable control")
    image = Image.frombytes("RGB", SIZE, raw, "raw", "BGRX")
    progress = playback(image, view, track)
    require(progress, f"{name}: progress differs from handset")
    item.update(view=view, track=track, v2=v2, mask=mask, live=current, source_us=csi["video_host_us"],
                metadata=provenance, pixels=metrics, progress=progress, a1_file=planes[pub["sha256"]][0].name,
                csi_file=rasters[owner["source_sha256"]][0].name)
    return raw, plane


def earlier_attempts(out, first, source, publications, rasters, planes):
    """Report any matched input seen while the cluster was still on BC."""
    frames = []
    for path in sorted(out.glob("??-audio.json"))[:-1]:
        attempt = read(path)
        if not (attempt.get("cluster") and attempt.get("current")):
            continue
        csi, a1 = (attempt[k]["header"] for k in ("cluster", "current"))
        if csi.get("video_sha256") != first["owner"]["source_sha256"]:
            continue
        j, p = (attempt["fpk"][side]["display"] for side in ("J285", "P3853"))
        if (j["context"], p["context"]) != (177, 32):
            continue
        publication = publications.get(a1["frame"])
        if not publication or publication["sha256"] != a1["sha256"]:
            continue
        require(source[csi["frame"]]["video_sha256"] == csi["video_sha256"], "Wrong control input")
        raw = pixels(va.pixels_for(rasters, csi["video_sha256"]))
        output = pixels(va.pixels_for(planes, a1["sha256"]))
        for key, rgb in (("current", output), ("cluster", raw)):
            require(np.array_equal(np.asarray(Image.open(out / f"{path.stem}-{key}.png")), rgb),
                    "Live control differs from archive")
        box = LAYOUT[first["view"]]["body"]
        error = np.abs(project(raw, box) - crop(output, box))
        frames.append(dict(sample=path.stem, publication=publication, same_csi_sha256=csi["video_sha256"],
                           j285=j, p3853=p, nonblack=int(crop(output, box).any(axis=2).sum()),
                           errors=int((error > 1).any(axis=2).sum())))
    return frames


def archive(run, verify):
    # retention.check_run requires a real path with no symlink in any component.
    if not verify:
        from asi_cell import offline_cell
        offline_cell()
    runs = Path(os.environ["A3_ASI_RUNS"]) if verify and "A3_ASI_RUNS" in os.environ else RUNS
    require(runs.is_absolute(), "Expected an absolute archive path")
    return runs / run, QA / run


def analyze(run, verify, control=False):
    root, out = archive(run, verify)
    dest = out / ("control" if control else "a1")
    retention.check_run(root)
    before = transition.snapshot(root)
    report = dict(run=run, issues=[], clock="CLOCK_MONOTONIC",
                  timing="Ownership and publication times relative to origin_us. Receiver and live times absolute.",
                  model=dict(boxes=LAYOUT, tolerance=1, reference="A946", calibration="L083"),
                  scope="HYBRID ASI visual attribution only. Simulated phone. No audio or hardware claim.")
    events, source, paired, wrappers, rasters, planes, groups, _, pubs = media.recording(root, report)
    owners = media.ownership(events, source, paired, wrappers, groups, report["origin_us"], player=media.ASI_PLAYER)
    report["asi_latches"] = len(owners)
    receiver, provider = inputs(root, out, report, control)
    k28 = report["reported"]
    require(k28["k28_capture"] and k28["k28_rendering"] and k28["k28_composite"] == (not control),
            "K28 verdicts do not match the requested mode")
    uart = sync.analyze(root, display_tid=True)
    report.update(uart_summary=uart["uart_summary"], bridge=uart["diagnostics"]["bridge"],
                  confirmed_changes=uart["confirmed_changes"], display_tid_status=uart["display_tid"]["status"],
                  display_requests=uart["display_tid"].get("requests", []), samples_uart=uart["samples"],
                  uart_bytes={side: s["bytes"] for side, s in uart["uart"].items()},
                  uart_events={side: events[side] for side in ("MMI", "J285")})
    require(report["bridge"]["status"] == "ok" and report["session"]["bound"], "Incomplete UART bridge")
    for side, stream in uart["uart"].items():
        require(stream["bytes"] > 0 and not stream["errors"] and uart["uart_summary"][side]["decoder_ack"],
                f"Incomplete UART {side}")
    cases = list(targets(out))
    samples = report["samples"] = {name: select(row, groups, owners, report["origin_us"]) for name, row, _ in cases}
    packets = bands(root, {item["owner"]["seq"] for item in samples.values()})
    reader = fpk.Reader()
    photos = {}
    for name, row, view in cases:
        item = samples[name]
        data = packets[item["owner"]["seq"]]
        if view == 2:
            for side, stamp in item["owner"]["uart_us"].items():
                require(any(e["us"] == stamp and e["name"].endswith("state 3 context 32 view 2 focus 8")
                            for e in events[side]), "Missing large UART display state")
        raw, plane = verify_case(item, name, row, view, out, data, reader, receiver, provider, rasters, planes)
        photos[f"{name}-source.png"] = raw
        photos[f"{name}-a1.png"] = plane
    controls = earlier_attempts(out, samples[cases[0][0]], source, pubs, rasters, planes)
    if control:
        composite = read(root / "composite.json")
        failed, retry = composite["activations"]
        require(len(controls) == 1 and controls[0]["nonblack"] == 0 and controls[0]["errors"] > 1000
                and failed["request_us"] < controls[0]["publication"]["published_us"] < failed["until_us"]
                and not failed["matches"] and failed["context_us"] is None and failed["uart_us"]["J285"] is None
                and retry["matches"] and all(s["owner"]["request_us"] == retry["request_us"] for s in samples.values())
                and composite["failures"] == [f"No verified Audio composition after {failed['request_us']} us"],
                "Expected one missing J285 transition followed by an independently attributable retry")
        report.update(negative_control_verified=True, launcher_status=1, failures=composite["failures"],
                      earlier_attempts=controls, retry_us=retry["request_us"])
    large = [r for r in samples.values() if r["view"] == 2]
    covers_only = report["variant"].get("covers_only", False)
    expected = [0, 1] if covers_only else [0, 1, 1, 0, 0]
    require([r["track"]["index"] for r in large[-len(expected):]] == expected, "Missing large player sequence")
    for field in ("title", "cover"):
        require(len({r["pixels"][field]["sha256"] for r in large}) == 2, f"Indistinct {field}")
    if covers_only:
        require(report["gestures"] == ["play", "next"], "Unexpected action in stationary control")
    else:
        for i in [0, 1]:
            require(len({r["progress"]["progress_px"] for r in large if r["track"]["index"] == i}) >= 2,
                    "No visible progression for track")
    require(before == transition.snapshot(root), "Recording changed during analysis")
    report["passed"] = not control
    if not verify:
        dest.mkdir(exist_ok=False)
    for name, raw in photos.items():
        path = dest / name
        if not verify:
            Image.frombytes("RGB", SIZE, raw, "raw", "BGRX").save(path)
        require(np.array_equal(np.asarray(Image.open(path)), pixels(raw)), f"Export changed: {name}")
    report["png"] = {name: sha256(dest / name) for name in photos}
    target = dest / "report.json"
    if verify:
        require(json.loads(json.dumps(report)) == read(target), "Audit differs from stored evidence")
    else:
        save(target, report)
    outcome = "K28 FAILED, negative control and retry only" if control else "K28 passed"
    print(f"{run}: {outcome}, verified {len(cases)} A1 samples, {len(large)} large, two titles and covers, "
          f"{len(owners)} ASI latches, stage={bool(report['stage'])}, report={sha256(target)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    parser.add_argument("--verify", action="store_true", help="Compare artifacts without writing files")
    parser.add_argument("--negative-control", action="store_true",
                        help="Require a failed first Audio activation and the same CSI input on a successful retry")
    args = parser.parse_args()
    require(re.fullmatch(r"L9[0-9]{2}", args.run), "Expected an L9xx run")
    os.umask(0o077)
    analyze(args.run, args.verify, args.negative_control)
