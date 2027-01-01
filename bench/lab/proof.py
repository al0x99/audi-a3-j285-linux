"""Verify archived Linux A1 needle readings and command latency offline.

Times are CLOCK_MONOTONIC microseconds relative to lifecycle.trace's origin
or the host launch of an explicitly uninstrumented x86 session.
Only a new, simultaneous pair latched after the SPI ACK and published before
the next issue time counts as a response. A late sighting records pixels,
without attributing them to the superseded command.
The separate terminal measurement describes the final settled readings.
It never repairs a gap in the transition or changes its pass/fail decision.
"""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import zlib

import numpy as np
from PIL import Image
from scipy import ndimage

if __package__:
    from . import dials, retention, sync
    from .capture import decode, publication_planes
else:
    import dials, retention, sync
    from capture import decode, publication_planes


SIZE = (1920, 720)
PIXELS = SIZE[0] * SIZE[1]
MAX_AGE_US = 2_500_000
TOLERANCE_DEG = 0.5  # B2-scale, equivalent to 16 rpm and 0.4/0.8 km/h.
MIN_TERMINAL_LATCHES = 3
MIN_TERMINAL_US = 1_000_000


def load(path):
    return json.loads(path.read_bytes())


def publications(directory, events, origin, end, rejected):
    """Bind each publication to the latest actual latch, even for repeated pixels."""
    proofs = defaultdict(list)
    for proof in events["gpu.proof"]:
        proofs[proof["tick"], proof["frame"]].append(proof)
    present = events["gpu.present"]
    times = [p["us"] for p in present]
    frames = [p["frame"] for p in present]
    rows = load(directory / "published.json")
    planes = publication_planes(directory, load(directory / "planes.json"), rows)
    plane_times = [t for t, _ in planes]
    if any(any(a >= b for a, b in zip(values, values[1:])) for values in (times, frames, plane_times)):
        raise ValueError("Unordered A1 recording")
    if any(a["latch"] >= b["latch"] for a, b in zip(present, present[1:])):
        raise ValueError("Unordered GPU latch")

    verified = {}
    if any(a["frame"] >= b["frame"] or a["monotonic_us"] > b["monotonic_us"]
           or a["host_us"] > b["host_us"] for a, b in zip(rows, rows[1:])):
        raise ValueError("Unordered A1 publications")
    for row in rows:
        frame = row["frame"]
        stamp = row["monotonic_us"] - origin
        published = row["host_us"] - origin
        index = bisect_right(times, stamp)
        if index != bisect_right(frames, frame):
            rejected["latch_time_frame_disagree"] += 1
            continue
        plane = bisect_right(plane_times, row["monotonic_us"])
        if not (index and plane and 0 <= stamp <= published < end
                and row.get("category") == "HYBRID" and row.get("plane") == "A1"):
            rejected["publication"] += 1
            continue
        plane_us, state = planes[plane - 1]
        plane_us -= origin
        latch = present[index - 1]
        if plane_us <= latch["us"]:
            rejected["plane_not_after_latch"] += 1
            continue
        if index < len(times) and published >= times[index]:
            rejected["publication_after_next_latch"] += 1
            continue
        if not (state.get("planeEnables") == ["A1"] and state.get("blockedMask") == 0
                and latch["frame"] <= state["frame"] <= frame
                and row["different"] == state["different"] == latch["different"] > 0):
            rejected["plane"] += 1
            continue
        if not (0 <= latch["us"] and published - latch["us"] <= MAX_AGE_US):
            rejected["stale"] += 1
            continue
        matches = proofs[latch["tick"], latch["frame"]]
        if len(matches) != 1:
            rejected["missing_or_duplicate_proof"] += 1
            continue
        proof = matches[0]
        if not (proof.get("valid") is True and proof.get("clock_source") == "matching_latch"
                and proof["us"] == latch["us"] and proof.get("dma") == "1350/1350"
                and proof["target"] == proof["scan"] and proof["ggtt"] == latch["live"]
                and 0 < proof["draws"] <= latch["draws"]
                and all(e.get("pending") == e.get("resets") == 0 for e in (proof, latch))):
            rejected["dma"] += 1
            continue
        verified[frame] = dict(latch=latch["latch"], tick=latch["tick"], latch_frame=latch["frame"],
                               us=latch["us"], publication_frame=frame, published_us=published,
                               plane_frame=state["frame"], plane_us=plane_us,
                               metadata_us=stamp, sha256=row["sha256"], crc32=proof["scan"])
    return verified


def measure(data, file, publication):
    if len(data) != 4 * PIXELS or hashlib.sha256(data).hexdigest() != publication["sha256"]:
        raise ValueError("BGRX size or SHA-256 mismatch")
    if zlib.crc32(data) != publication["crc32"]:
        raise ValueError("BGRX CRC32 differs from A1 scan")
    # B2-scale excludes the partial startup dials even when red needles are visible.
    green = np.frombuffer(data, np.uint8).reshape(720, 1920, 4)[:, :, 1]
    labels, _ = ndimage.label(green > 115, np.ones((3, 3)))
    rims = sorted((x.start + x.stop) / 2 for y, x in ndimage.find_objects(labels)
                  if x.stop - x.start >= 500 and y.stop - y.start >= 480)
    rgb = Image.frombytes("RGB", SIZE, data, "raw", "BGRX")
    scales = dials.scales(data)
    return dict(file=file, sha256=publication["sha256"], crc32=publication["crc32"],
                rgb_sha256=hashlib.sha256(rgb.tobytes()).hexdigest(),
                observed=dials.read(data), classic_rims=rims == [375, 1545],
                scales=scales, graduated=all(d["verified"] for d in scales.values()),
                controls=[], presentations=[])


def rasters(directory, verified, origin, instance, issues):
    """Use only the pixels. A control's saved input and readings are not measurements."""
    saved = {}
    # The recorder stores the first file for each SHA, even if its plane sample
    # preceded that latch. Its bytes can prove a later publication, never its time.
    original = {r["frame"]: r for r in load(directory / "published.json")}
    by_digest = {}
    for pub in verified.values():
        prior = by_digest.setdefault(pub["sha256"], pub)
        if prior["crc32"] != pub["crc32"]:
            raise ValueError("Conflicting A1 scan CRCs for one SHA-256")
    for path in sorted([*directory.glob("live-*.bgrx"), *directory.glob("live-*.bgrx.zlib")]):
        try:
            frame = int(path.name.split(".", 1)[0].removeprefix("live-"))
            source = original[frame]
            if source["plane"] != "A1" or source["category"] != "HYBRID":
                raise ValueError("Capture does not identify an A1 publication")
            pub = by_digest[source["sha256"]]
            image = measure(decode(path), path.name, pub)
            image.update(file_frame=frame, file_publication_verified=frame in verified)
            saved[pub["sha256"]] = image
        except (KeyError, ValueError, OSError) as exc:
            issues.append(f"{path.name}: invalid A1 capture ({exc})")

    controls = directory / "controls"
    paths = set(controls.glob("*.json")) | {p.with_suffix(".json") for p in controls.glob("*.png")}
    for path in sorted(paths):
        png = path.with_suffix(".png")
        file = str(png.relative_to(directory))
        try:
            record = load(path)
            if isinstance(record, dict) and record.get("source") == "A1 export":
                # Offline exports can corroborate an archive, never supply a missing sample.
                archived = saved[record["sha256"]]
                if (set(record) != {"source", "sha256", "raw"}
                        or not isinstance(record["raw"], str)
                        or record["raw"].removesuffix(".zlib") != archived["file"].removesuffix(".zlib")
                        or not archived["file"].startswith("live-")):
                    raise ValueError("Export does not identify a verified A1 capture")
                with Image.open(png, formats=["PNG"]) as image:
                    if (image.size != SIZE or image.mode != "RGB"
                            or hashlib.sha256(image.tobytes()).hexdigest() != archived["rgb_sha256"]):
                        raise ValueError("Export differs from archived BGRX")
                archived.setdefault("exports", []).append(file)
                continue
            meta = record["meta"]
            source = original[meta["frame"]]
            pub = verified.get(meta["frame"])
            sha = source["sha256"]
            if not (meta["category"] == "HYBRID" and meta["plane"] == "A1" and meta["sha256"] == sha
                    and meta["monotonic_us"] == source["monotonic_us"]
                    and source["category"] == meta["category"] and source["plane"] == meta["plane"]
                    and (not pub or (pub["sha256"] == sha and origin + pub["metadata_us"] == meta["monotonic_us"]))
                    and (not record.get("input") or record["input"]["instance"] == instance)):
                raise ValueError("Control does not identify this session's A1 publication")
            with Image.open(png, formats=["PNG"]) as image:
                if image.size != SIZE or image.mode != "RGB":
                    raise ValueError("Expected a 1920x720 RGB PNG")
                if sha in saved:
                    if pub and pub["crc32"] != saved[sha]["crc32"]:
                        raise ValueError("Control latch CRC32 differs from archived BGRX")
                    if hashlib.sha256(image.tobytes()).hexdigest() != saved[sha]["rgb_sha256"]:
                        raise ValueError("PNG differs from archived BGRX")
                    if not pub:
                        saved[sha].setdefault("excluded_controls", []).append(file)
                        continue
                    check = "RGB SHA-256"
                else:
                    if not pub:
                        raise ValueError("Unverified control cannot supply missing pixels")
                    # PNG strips X. Accept a padding candidate only if both digests agree.
                    raw = bytearray(image.tobytes("raw", "BGRX"))
                    if hashlib.sha256(raw).hexdigest() != sha:
                        raw[3::4] = b"\xff" * PIXELS
                    saved[sha] = measure(raw, file, pub)
                    check = f"SHA-256 and CRC32 with X={raw[3]}"
            saved[sha]["controls"].append(dict(file=file, check=check, frame=meta["frame"],
                                                latch=pub["latch"], published_us=pub["published_us"]))
        except (KeyError, ValueError, OSError, TypeError, Image.DecompressionBombError) as exc:
            issues.append(f"{file}: invalid control ({exc})")
    return saved


def angles_for(kmh, rpm):
    return dict(kmh=145 + 1.25 * min(kmh, 120) + .625 * max(kmh - 120, 0), rpm=145 + rpm / 32)


def check_shadows(directory, samples, requests, issues):
    """Corroborate a partly dark tick within one uninterrupted command window."""
    def pixels(row):
        publication, image = row
        data = decode(directory / image["file"])
        if (hashlib.sha256(data).hexdigest() != publication["sha256"]
                or zlib.crc32(data) != publication["crc32"]):
            raise ValueError("Archived pixels changed during shadow verification")
        return data

    boundaries = [request["issued_us"] for request in requests]
    original = list(samples)
    for i, (pub, frame) in enumerate(original):
        if frame["graduated"] or not frame["classic_rims"] or not all(frame["observed"].values()):
            continue
        # Allow one intervening occlusion, but never mix sessions, missing
        # latches, reference frames derived from PNGs, or different commands.
        for left, right in ((i-1, i+1), (i-1, i+2), (i-2, i+1)):
            if left < 0 or right >= len(original):
                continue
            start, first = original[left]
            stop, last = original[right]
            window = original[left:right+1]
            if (not first["graduated"] or not last["graduated"]
                    or not first["classic_rims"] or not last["classic_rims"]
                    or not all(f["file"].startswith("live-") for _, f in window)
                    or not 0 < stop["published_us"] - start["us"] <= MAX_AGE_US
                    or bisect_right(boundaries, start["us"]) != bisect_right(boundaries, stop["published_us"])
                    or not all(a["latch"]+1 == b["latch"] and a["us"] < b["us"]
                               for (a, _), (b, _) in zip(window, window[1:]))):
                continue
            try:
                scales = dials.scales_with_references(pixels(original[i]), pixels(original[left]),
                                                       pixels(original[right]))
            except (OSError, ValueError) as exc:
                issues.append(f"{frame['file']}: invalid reference ({exc})")
                break
            if all(s["verified"] for s in scales.values()) and any("shadow" in s for s in scales.values()):
                proof = dict(latch=pub["latch"], references=[start["latch"], stop["latch"]],
                             reference_sha256=[start["sha256"], stop["sha256"]], scales=scales)
                frame.setdefault("shadow_checks", []).append(proof)
                # Only this specific latch may use the corroboration.
                samples[i] = (pub, dict(frame, scales=scales, graduated=True))
                break


def reading(pub, capture, angles):
    observed = capture["observed"]
    if (capture["classic_rims"] and capture["graduated"] and all(
            observed.get(k) and isinstance(observed[k]["reading"], (int, float)) for k in angles)):
        errors = {k: round(observed[k]["angle"] - angles[k], 5) for k in angles}
        return dict(**pub, file=capture["file"], observed=observed, error_deg=errors)


def timing(row, result):
    issued, received, ack = result["issued_us"], result["request_us"], result["ack_us"]
    return dict(**row, issued_to_latch_us=row["us"] - issued,
                request_to_latch_us=row["us"] - received, ack_to_latch_us=row["us"] - ack,
                issued_to_publication_us=row["published_us"] - issued,
                ack_to_publication_us=row["published_us"] - ack)


def terminal(result, stop, samples, missing):
    """Measure only the final uninterrupted on-target block. No transition credit."""
    out = dict(stable=False, window_end_us=stop, latches=0, duration_us=0)
    if result["ack_us"] is None or result["status"] == "missing_or_inconsistent_kss":
        return dict(out, status="unverified_input")
    block = []
    for pub, capture in reversed(samples):
        if pub["published_us"] >= stop:
            continue
        if pub["us"] <= result["ack_us"]:
            break
        if block and (block[-1]["latch"] != pub["latch"] + 1
                      or not 0 < block[-1]["us"] - pub["us"] <= MAX_AGE_US):
            break
        sample = reading(pub, capture, result["expected_deg"])
        if not sample or not all(abs(v) <= TOLERANCE_DEG for v in sample["error_deg"].values()):
            break
        block.append(sample)
    if not block:
        return dict(out, status="no_terminal_pair")
    block.reverse()
    first, last = block[0], block[-1]
    out.update(first=timing(first, result), last=last, latches=len(block), duration_us=last["us"] - first["us"],
               distinct_images=len({r["sha256"] for r in block}),
               max_error_deg={k: max(abs(r["error_deg"][k]) for r in block) for k in result["expected_deg"]})
    if any(last["us"] < t < stop for t in missing):
        return dict(out, status="unverified_tail")
    if stop - last["us"] > MAX_AGE_US:
        return dict(out, status="stale")
    for row in block[MIN_TERMINAL_LATCHES - 1:]:
        if row["us"] - first["us"] >= MIN_TERMINAL_US:
            return dict(out, status="stable", stable=True, confirmed_latch=row["latch"],
                        confirmed_publication_us=row["published_us"])
    return dict(out, status="short")


def response(request, ack, stop, samples, previous=None):
    kmh, rpm = request["speed_kmh"], request["tach_rpm"]
    expected = dict(kmh=kmh, rpm=rpm)
    angles = angles_for(**expected)
    prior = angles_for(**(previous or dict(kmh=0, rpm=0)))
    issued, received = request["issued_us"], request["us"]
    result = dict(seq=request["seq"], expected=expected, expected_deg=angles, issued_us=issued,
                  request_us=received, ack_us=ack, window_end_us=stop, prior_matches=0,
                  issued_to_ack_us=ack - issued if ack is not None else None,
                  request_to_ack_us=ack - received if ack is not None else None,
                  last_prior_match=None, first_sighting=None, first_correct=None,
                  baseline=None, last_in_window=None, passed=False,
                  status="no_ack" if ack is None else "no_response")

    before = None
    anchor = None
    required = {key for key, value in expected.items() if value !=
                (previous[key] if previous else 0)}
    if not kmh and not rpm:
        required = set(expected)
    result["changes_required"] = sorted(required)
    result["stable_latches"] = 0
    result["changed"] = []
    for pub, capture in samples:
        if result["passed"] or (result["first_sighting"] and pub["published_us"] >= stop):
            break
        sample = reading(pub, capture, angles)
        if not sample:
            before = anchor = None
            continue
        observed = sample["observed"]
        match = all(abs(e) <= TOLERANCE_DEG for e in sample["error_deg"].values())
        if pub["us"] < issued and match:
            result["prior_matches"] += 1
            result["last_prior_match"] = sample
        if before and (pub["latch"] != before["latch"] + 1 or pub["us"] - before["us"] > MAX_AGE_US):
            before = anchor = None
        if pub["published_us"] < issued:
            anchor = sample if (issued - pub["us"] <= MAX_AGE_US and all(
                abs(observed[k]["angle"] - prior[k]) <= TOLERANCE_DEG for k in prior)) else None
            result["baseline"] = anchor
        if ack is None or pub["us"] <= ack:
            # A matching latch predating the ACK cannot be an effect of it,
            # even if its publication crossed the issue time.
            if match:
                anchor = None
            before = sample
            continue
        if pub["published_us"] < stop:
            result["last_in_window"] = sample
        if match and result["first_sighting"] is None:
            result["first_sighting"] = timing(sample, result)
        if pub["published_us"] >= stop:
            if match:
                result["status"] = "late"
                break
            continue
        if match:
            changed = {key for key in expected if anchor and abs(
                anchor["observed"][key]["angle"] - observed[key]["angle"]) > 2 * TOLERANCE_DEG}
            result["changed"] = sorted(changed)
            if not anchor:
                result["status"] = "interrupted" if result["baseline"] else "missing_baseline"
            elif not required or not required <= changed:
                result["status"] = "unchanged_or_partial"
            else:
                previous_match = all(abs(e) <= TOLERANCE_DEG for e in before["error_deg"].values())
                result["stable_latches"] = 2 if previous_match else 1
                result["passed"] = previous_match and before["us"] > ack
                result["status"] = "matched" if result["passed"] else "single_latch"
                if result["passed"]:
                    result["first_correct"] = timing(before, result)
                    result["confirmed_latch"] = pub["latch"]
        before = sample
    return result


def recorded_events(directory):
    if __package__:
        from . import bench
    else:
        import bench
    import mmi_j285_lab as k28
    trace = directory / "lifecycle.trace"
    if trace.is_file():
        try:
            origin, events, totals = k28.decode(trace, load(directory / "sites.json"))
        except RuntimeError as exc:
            raise ValueError("Incomplete lifecycle trace") from exc
        if totals != load(directory / "totals.json"):
            raise ValueError("Lifecycle counts differ from the original observations")
        events.extend(k28.graphics_timeline(directory, origin))
    else:
        # Never infer missing guest calls for a deliberately uninstrumented session.
        session = load(directory / "x86.json")
        if (session["observer"] != "none" or "-plugin" in load(directory / "run.json")["command"]
                or load(directory / "unobserved.json")["plugins"] != []):
            raise ValueError("Unexpected missing lifecycle")
        origin, events = session["host_us"], []
    display, _, problems = k28.display_trace(directory, origin)
    if problems:
        raise ValueError(f"Invalid DMA trace: {problems}")
    events.extend(display)
    for row in load(directory / "vehicle.json"):
        row["us"] = row.pop("host_us") - origin
        events.append(row)
    events.extend(dict(us=t-origin, name=name) for t, name in load(directory / "host.json"))
    events.sort(key=lambda e: e["us"])
    if trace.is_file():
        if events != retention.timeline(directory):
            raise ValueError("Saved timeline differs from the original observations")
        return origin, "lifecycle", events
    return origin, "host_only", events


def menu_times(directory, events, origin):
    """Bound the final state before a new display request, including an unacknowledged one."""
    times = [e["us"] for e in events["sync.display"]]
    rows, status = sync.read_rows(directory / "rudi-browser.jsonl")
    if status not in ("ok", "missing", "empty"):
        return None
    for row in rows:
        if (row.get("direction") == "HMI" and row.get("command") == "insert"
                and row.get("path") == "/mmidisplayrequests"):
            if row.get("run") != directory.name:
                return None
            times.append(row["host_us"] - origin)
    return times


def observation_issue(ends):
    """The lifecycle footer and the last frame cannot bound a command window."""
    if not ends:
        return "Missing observation.end"
    if len(ends) != 1:
        return "Duplicate observation.end"
    if type(ends[0]) is not int or ends[0] <= 0:
        return "Invalid observation.end timestamp"
    return None


def analyze(directory: Path) -> dict:
    origin, evidence, rows = recorded_events(directory)
    events = defaultdict(list)
    for event in rows:
        events[event["name"]].append(event)
    ends = [event["us"] for event in events["observation.end"]]
    issue = observation_issue(ends)
    if issue:
        path = directory / "scenario.json"
        scenario = load(path).get("scenario") if path.is_file() else None
        # Keep the normal report shape for offline consumers, without
        # qualifying any publication, terminal state or input latency.
        return dict(run=directory.name, clock="CLOCK_MONOTONIC", origin_us=origin, end_us=None,
                    evidence=evidence, instance=None, scenario=scenario, passed=False,
                    status="FAIL", reason=issue, issues=[issue],
                    p57="FAIL" if scenario == "P57" else "NOT TESTED",
                    tolerance_deg=TOLERANCE_DEG, max_publication_age_us=MAX_AGE_US,
                    terminal_states=dict(stable=0, total=0, min_latches=MIN_TERMINAL_LATCHES,
                                         min_duration_us=MIN_TERMINAL_US),
                    commands=[], frames=[], verified_latches=0, unverified_latches=[],
                    rejected_publications={})
    end = ends[0]
    vehicle = load(directory / "vehicle.json")
    for row in vehicle:
        row["us"] = row.pop("host_us") - origin
    requests = [r for r in vehicle if r["name"] == "vehicle.request"]
    # A missing request would silently extend the previous response window.
    if requests != events["vehicle.request"]:
        raise ValueError("Vehicle requests disagree with timeline")
    for request in requests:
        request["issued_us"] -= origin
    instance = requests[0]["instance"] if requests else None
    issues, rejected = [], Counter()
    verified = publications(directory, events, origin, end, rejected)
    saved = rasters(directory, verified, origin, instance, issues)
    samples, seen = [], set()
    for pub in sorted(verified.values(), key=lambda p: p["published_us"]):
        capture = saved.get(pub["sha256"])
        if capture is None or capture["crc32"] != pub["crc32"]:
            rejected["unverified_pixels"] += 1
            continue
        if pub["latch"] in seen:
            continue
        seen.add(pub["latch"])
        samples.append((pub, capture))
        capture["presentations"].append({k: v for k, v in pub.items() if k not in ("sha256", "crc32")})

    check_shadows(directory, samples, requests, issues)
    commands = []
    wire = [e for e in events["kss.instruments"] if e["command"] and e["us"] <= end]
    sequence = [r["seq"] for r in requests]
    scenario = None
    if (directory / "scenario.json").exists():
        if __package__:
            from .drive import plan
        else:
            from drive import plan
        trial = load(directory / "scenario.json")
        scenario = trial["scenario"]
        expected = plan(scenario, trial["parameters"].get("key"))
        actual = [{k: row[k] for k in ("speed_kmh", "tach_rpm", "key") if k in row} for row in requests]
        if (trial["run"] != directory.name or trial["status"] != "delivered"
                or expected != trial["plan"] or actual != expected
                or [r["seq"] for r in trial["records"]] != sequence
                or [r["target"] for r in trial["records"]] != expected
                or any(r["instance"] != instance for r in trial["records"])):
            issues.append("Incomplete scenario or different command sequence")
    if list(dict.fromkeys(e["command"] for e in wire)) != sequence or any(
            b["command"] < a["command"] for a, b in zip(wire, wire[1:])):
        issues.append("KSS command sequence differs from the request log")
    for i, request in enumerate(requests):
        seq = request["seq"]
        stop = requests[i + 1]["issued_us"] if i + 1 < len(requests) else end
        if not (request["instance"] == instance and instance and type(seq) is int and seq > 0
                and type(request["speed_kmh"]) is int and 0 <= request["speed_kmh"] <= 300
                and type(request["tach_rpm"]) is int and 0 <= request["tach_rpm"] <= 8000
                and 0 <= request["issued_us"] <= request["us"] < stop <= end
                and (not i or requests[i - 1]["seq"] < seq)):
            raise ValueError(f"Inconsistent vehicle request {seq}")
        keys = ("instance", "seq", "speed_kmh", "tach_rpm", "key")
        acks = [a for a in vehicle if a["name"] == "vehicle.spi_ack" and a["seq"] == seq]
        traced = [a for a in events["vehicle.spi_ack"] if a["seq"] == seq]
        ack = None
        if (len(acks) == 1 and acks == traced and request["us"] <= acks[0]["us"] <= end
                and all(acks[0].get(k) == request.get(k) for k in keys)):
            ack = acks[0]["us"]
        result = response(request, ack, stop, samples, commands[-1]["expected"] if commands else None)
        payloads = [e for e in wire if e["command"] == seq]
        result["kss_us"] = payloads[0]["us"] if payloads else None
        if (not payloads or ack is None or not request["issued_us"] <= payloads[0]["us"] <= ack
                or any((e["speed"], e["rpm"]) != (request["speed_kmh"], request["tach_rpm"])
                       for e in payloads)):
            result.update(status="missing_or_inconsistent_kss", passed=False)
        commands.append(result)

    missing = {p["latch"]: p["us"] for p in events["gpu.present"]
               if p.get("different") and 0 <= p["us"] < end and p["latch"] not in seen}
    unverified = list(missing)
    menus = menu_times(directory, events, origin)
    for command in commands:
        if menus is None:
            command["terminal"] = dict(stable=False, status="unverified_window")
            continue
        stop = command["window_end_us"]
        stop = min((t for t in menus if command["issued_us"] <= t < stop), default=stop)
        command["terminal"] = terminal(command, stop, samples, missing.values())
    passed = bool(commands) and all(c["passed"] for c in commands) and not issues and not unverified
    p57 = "NOT TESTED" if scenario != "P57" else (
        "PASS" if passed and len(commands) == 5 and sequence == [1, 2, 3, 4, 5] else "FAIL")
    return dict(run=directory.name, clock="CLOCK_MONOTONIC", origin_us=origin, end_us=end, evidence=evidence,
                instance=instance, scenario=scenario, tolerance_deg=TOLERANCE_DEG, max_publication_age_us=MAX_AGE_US,
                passed=passed, p57=p57,
                terminal_states=dict(stable=sum(c["terminal"]["stable"] for c in commands), total=len(commands),
                                     min_latches=MIN_TERMINAL_LATCHES, min_duration_us=MIN_TERMINAL_US),
                commands=commands, frames=list(saved.values()), verified_latches=len(samples),
                unverified_latches=unverified, rejected_publications=dict(rejected), issues=issues)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        report = analyze(args.directory)
        print(json.dumps(report, allow_nan=False))
        if report["end_us"] is None or not report["passed"]:
            raise SystemExit(1)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps(dict(passed=False, error=str(exc))))
        raise SystemExit(1)
