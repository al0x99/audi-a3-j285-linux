"""Recompute independent clocks and instrument latency from a closed Linux recording."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from . import analyze, performance, proof
else:
    import analyze
    import performance
    import proof


def scan_timings(root):
    """Recheck the scan log against the recorder and the publications before timing it."""
    recording = performance.load(root, "recording.json", {})
    options = performance.load(root, "experiment.json", {}).get("args", {})
    reserved = options.get("scan_preallocate") == "True"
    if (recording.get("scan_preallocate", False) is not reserved
            or reserved and (recording.get("scan_store") != "tmpfs" or options.get("scan_store") != "tmpfs")):
        raise ValueError("Inconsistent A1 reservation mode")
    meta = recording.get("scan_requests")
    if not meta:
        if reserved or (root / "scan-requests.json").exists() or options.get("scan_poll_ms", "20") != "20":
            raise ValueError("Missing scan request manifest")
        return None
    timed = "allocation_cpu_clock" in meta
    if timed and (not reserved or meta["allocation_cpu_clock"] != "CLOCK_THREAD_CPUTIME_ID"):
        raise ValueError("Invalid A1 allocation clock")
    with proof.retention.reader(root / "scan-requests.json") as stream:
        raw = stream.read()
    if meta["file"] != "scan-requests.json" or hashlib.sha256(raw).hexdigest() != meta["sha256"]:
        raise ValueError("Invalid scan request digest")
    log = json.loads(raw)
    rows = log["attempts"]
    poll = log["scan_poll_ms"]
    interval = int(options["capture_ms"]) * 1000
    host = performance.load(root, "host.json")
    launch, = (t for t, name in host if name == "qemu.launch")
    end, = (t for t, name in host if name == "observation.end")
    if (log["run"] != root.name or log["version"] != 1 or log["clock"] != "CLOCK_MONOTONIC"
            or type(poll) is not int or poll not in (1, 2, 5) or poll != recording["scan_poll_ms"]
            or str(poll) != options["scan_poll_ms"] or interval <= 0 or not 0 < launch < end
            or type(recording.get("interval_ms")) is not int or recording["interval_ms"] * 1000 != interval
            or len(rows) != meta["attempts"]):
        raise ValueError("Inconsistent scan log")
    publications = performance.load(root, "published.json")
    proof.publication_planes(root, performance.load(root, "planes.json"), publications)
    checks = performance.load(root, "plane-confirmations.json")["samples"]
    phases: tuple[str, ...] = ("start_us", "ready_us", "snapshot_us", "check_start_us",
                               "check_end_us", "published_us", "end_us")
    if reserved:
        phases = ("start_us", "reserved_us", *phases[1:])
    if timed:
        phases = ("start_us", "fallocate_start_us", "fallocate_stop_us", *phases[1:])
    outcomes: Counter[str] = Counter()
    completed: list[tuple[int, int]] = []
    preparation: list[int] = []
    metadata: list[int] = []
    last = launch
    next_due = launch
    allocation = {"fallocate_start_us", "fallocate_stop_us", "fallocate_cpu_us"}
    expected = allocation if timed else set()
    for row in rows:
        if allocation & row.keys() != expected:
            raise ValueError("Inconsistent A1 allocation timing fields")
        values = [row[k] for k in phases if k in row]
        if (("reserved_us" in row) != reserved or any(type(t) is not int for t in values)
                or row["start_us"] < max(last, next_due)
                or values != sorted(values) or not row["start_us"] < row["end_us"] <= end
                or type(row["waits"]) is not int or row["waits"] < 0
                or row["ready_us"] - row.get("reserved_us", row["start_us"]) < row["waits"] * poll * 1000
                or row["bytes_observed"] != 1920 * 720 * 4 + 8):
            raise ValueError("Invalid scan interval")
        if timed:
            cpu = row["fallocate_cpu_us"]
            if type(cpu) is not int or not 0 <= cpu <= row["reserved_us"] - row["start_us"]:
                raise ValueError("Invalid A1 allocation CPU time")
        last = row["end_us"]
        next_due = row["start_us"] + interval
        outcomes[row["outcome"]] += 1
        if row["outcome"] == "published":
            if len(values) != len(phases) or len(completed) >= len(checks):
                raise ValueError("Missing publication stage")
            check = checks[len(completed)]
            state = check["state"]
            if (row["check_start_us"] >= row["check_end_us"]
                    or row["check_start_us"] != check["start_us"] or row["check_end_us"] != check["stop_us"]
                    or row["after_frame"] != row["frame"] or row["frame"] != state["frame"]
                    or row["before_frame"] > row["frame"] or row["different"] != state["different"]):
                raise ValueError("Scan and A1 confirmation disagree")
            # The recorder stamps current.json after preparing the pixels, before publishing the metadata.
            stamp = check["monotonic_us"]
            preparation.append(stamp - row["check_end_us"])
            metadata.append(row["published_us"] - stamp)
            completed.append((row["frame"], row["published_us"]))
        elif "published_us" in row:
            raise ValueError("Inconsistent rejected scan")
        elif row["outcome"] in ("advanced_plane", "inconsistent_plane") and (
                len(values) != len(phases) - 1 or row["check_start_us"] >= row["check_end_us"]
                or not 0 <= row["before_frame"] <= row["frame"] or row["different"] <= 0
                or (row["outcome"] == "advanced_plane" and row["after_frame"] <= row["frame"])):
            raise ValueError("Inconsistent rejected scan")
    actual = [(r["frame"], r["host_us"]) for r in publications]
    rejected = {key: n for key, n in outcomes.items() if key != "published"}
    if (completed != actual or outcomes != log["summary"]["outcomes"]
            or rejected != recording["plane_confirmations"]["rejected"]):
        raise ValueError("Publication journal and scan outcomes disagree")
    pairs = dict(total=("start_us", "end_us"), wait=("start_us", "ready_us"),
                 read_bmp=("ready_us", "snapshot_us"), check=("check_start_us", "check_end_us"),
                 publish=("check_end_us", "published_us"), finish=("published_us", "end_us"))
    if reserved:
        pairs.update(reserve=("start_us", "reserved_us"), after_reserve=("reserved_us", "ready_us"))
    if timed:
        pairs["fallocate"] = ("fallocate_start_us", "fallocate_stop_us")
    durations = {key: performance.distribution(
        row[end] - row[start] for row in rows if start in row and end in row)
        for key, (start, end) in pairs.items()}
    if timed:
        durations["fallocate_cpu"] = performance.distribution(row["fallocate_cpu_us"] for row in rows)
    durations["prepare_publication"] = performance.distribution(preparation)
    durations["publish_metadata"] = performance.distribution(metadata)
    peak = None
    if completed:
        # Report both phases for the same frame. Their separate maxima can refer to different requests.
        index = max(range(len(completed)), key=lambda i: preparation[i] + metadata[i])
        peak = {"frame": completed[index][0], "prepare_us": preparation[index],
                "metadata_us": metadata[index], "total_us": preparation[index] + metadata[index]}
    return {"outcomes": outcomes, "durations_us": durations, "slowest_publication": peak}


def first_motion(command, samples):
    """Bound the first observable movement with a continuous series of verified A1 latches."""
    baseline = command.get("baseline")
    if not baseline or not command["passed"] or not command["changes_required"]:
        return None
    anchor = baseline["observed"]
    previous = baseline
    limit = 2 * proof.TOLERANCE_DEG
    for latch in range(baseline["latch"] + 1, command["first_correct"]["latch"] + 1):
        if latch not in samples:
            return None
        pub, frame = samples[latch]
        if (not 0 < pub["us"] - previous["us"] <= proof.MAX_AGE_US
                or pub["published_us"] >= command["window_end_us"]
                or not proof.reading(pub, frame, command["expected_deg"])):
            return None
        previous = pub
        axes = []
        for axis in command["changes_required"]:
            delta = frame["observed"][axis]["angle"] - anchor[axis]["angle"]
            target = command["expected_deg"][axis] - anchor[axis]["angle"]
            if abs(delta) > limit:
                if delta * target <= 0 or pub["us"] <= command["ack_us"]:
                    return None
                axes.append(axis)
        if axes:
            return dict(latch=latch, axes=axes, sha256=frame["sha256"],
                        latch_us=pub["us"] - command["issued_us"],
                        publish_us=pub["published_us"] - command["issued_us"])
    return None


def latency(root):
    if not (root / "scenario.json").is_file():
        return None
    result = proof.analyze(root)
    if result["run"] != root.name or result["clock"] != "CLOCK_MONOTONIC":
        raise ValueError("Inconsistent input evidence")
    samples = {}
    for frame in result["frames"]:
        shadows = {entry["latch"]: entry["scales"] for entry in frame.get("shadow_checks", ())}
        for pub in frame["presentations"]:
            if pub["latch"] in samples:
                raise ValueError("Duplicate input latch")
            # Scale occlusion is resolved per latch, even for an identical raster.
            scales = shadows.get(pub["latch"])
            observed = dict(frame, scales=scales, graduated=True) if scales else frame
            samples[pub["latch"]] = (pub, observed)
    commands = []
    for item in result["commands"]:
        motion = first_motion(item, samples)
        correct = item["first_correct"] if item["passed"] else None
        terminal = item["terminal"]
        stable = terminal["first"] if terminal["stable"] else None
        commands.append(dict(seq=item["seq"], target=item["expected"], status=item["status"],
                             ack_us=item["issued_to_ack_us"], first_motion=motion,
                             motion_us=motion and motion["latch_us"],
                             target_us=correct and correct["issued_to_latch_us"],
                             published_us=correct and correct["issued_to_publication_us"],
                             terminal_us=stable and stable["issued_to_latch_us"],
                             confirmed_us=(terminal["confirmed_publication_us"] - item["issued_us"]
                                           if stable else None)))
    keys = ("ack_us", "motion_us", "target_us", "published_us", "terminal_us", "confirmed_us")
    return dict(commands=commands, scenario=result["scenario"], p57=result["p57"],
                passed=result["passed"], issues=result["issues"], unverified=len(result["unverified_latches"]),
                durations={k: performance.distribution(row[k] for row in commands if row[k] is not None)
                           for k in keys})


def measure(root):
    root = Path(root)
    if not re.fullmatch(r"L\d{3,5}", root.name):
        raise ValueError("Expected a Linux run ID")
    experiment = performance.load(root, "experiment.json", {})
    runtime = performance.load(root, "run.json", {})
    if any(row.get("name") != root.name for row in (experiment.get("args", {}), runtime.get("options", {}))):
        raise ValueError("Experiment and runtime identities disagree")
    host = performance.load(root, "host.json", [])
    starts = [t for t, name in host if name == "qemu.launch"]
    ends = [t for t, name in host if name == "observation.end"]
    if len(starts) != 1 or len(ends) != 1 or not 0 < starts[0] < ends[0]:
        raise ValueError("Missing or ambiguous observation window")
    timing = performance.measure(root)
    scan = performance.load(root, "scanout.json", {})
    render = performance.load(root, "rendering.json", {})
    fpk = performance.load(root, "fpk.json", {})
    launcher = root.parent.parent / root.name
    log = launcher.with_suffix(".start.jsonl")
    exit_file = launcher.with_suffix(".exit")
    exit_code = None
    if log.is_file() and exit_file.is_file():
        rows = [json.loads(line) for line in log.read_bytes().splitlines()]
        if (len(rows) < 2 or rows[0]["event"] != "launcher_start" or rows[-1]["event"] != "launcher_exit"
                or any(row["run"] != root.name for row in rows) or rows[0]["pid"] != rows[-1]["pid"]
                or not rows[0]["monotonic_us"] < starts[0] < ends[0] < rows[-1]["monotonic_us"]
                or rows[-1]["exit_code"] != int(exit_file.read_text())):
            raise ValueError("Inconsistent launcher identity, interval or exit code")
        exit_code = rows[-1]["exit_code"]
    a1 = timing["a1"]
    console = analyze.supervision(root)
    reasons = []
    if (a1["status"] != "MEASURED" or not a1["verified"] or a1["verified"] != a1["visible"]
            or a1["discontinuities"] or a1["after_end"] or scan.get("continuous_a1") is not True
            or a1["verified"] != scan.get("valid") or a1["visible"] != scan.get("presented")
            or scan.get("issues") or scan.get("missing_latches")):
        reasons.append("incomplete_a1")
    if timing["issues"]:
        reasons.append("timing_or_profile")
    if exit_code != 0:
        reasons.append("launcher_failed" if exit_code is not None else "launcher_unverified")
    if experiment["args"].get("standalone") != "True" and fpk.get("ready") is not True:
        reasons.append("final_fpk_unverified")
    if render.get("passed") is not True:
        reasons.append("firmware_rendering")
    if scan.get("last", {}).get("resets") != 0:
        reasons.append("gpu_reset_or_missing_count")
    if any(value for k, value in console.items() if k != "vblank_warnings"):
        reasons.append("supervision")
    return dict(schema="audi-lab/benchmark-1", git=experiment["git"], utc=experiment["utc"],
                profile=experiment["args"], category=render.get("category"), timing=timing,
                launcher_exit=exit_code, final_fpk_ready=fpk.get("ready"),
                gpu_resets=scan.get("last", {}).get("resets"), console=console,
                rendering_failures=render.get("failures"), exclusions=reasons,
                scan_requests=scan_timings(root), instrument_latency=latency(root),
                browser_paint_us=None, reference_pixel_difference=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("run", help="Closed Linux recording ID or local path")
    args = parser.parse_args()
    path = performance.RUNS / args.run if re.fullmatch(r"L\d{3,5}", args.run) else Path(args.run)
    try:
        result = measure(path)
        json.dump(result, sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
        print()
    except (OSError, KeyError, ValueError, TypeError, IndexError) as error:
        parser.exit(1, f"Benchmark failed: {error}\n")


if __name__ == "__main__":
    main()
