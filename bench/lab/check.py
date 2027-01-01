#!/usr/bin/env python3
"""Recompute the Linux bench checks from local binaries and closed runs, without starting a VM."""
import argparse
import hashlib
import json
import subprocess

from bench import LINUX, RUNS, ROOT, sha256
import analyze
import capture
import dials
import performance
import proof
import retention
import status
import sync
import timebase
import video_audit


# SHA-256 of sorted LK31 manifest lines. The build directory recorded in
# provenance varies between installations, so check that file separately.
PROFILE_DIGESTS = {
    "reference": "53477fa4e241719a28c6ae087b091164f73a733993cf1a4e190c542252508d54",
    "vector": "ecd90ec50f0c670238dde511515d92350756800dd12c911d094c87a311e9e8c7",
    "k29-kvm-memo-refresh-dac": "8e8e16d6d88c7e9e7ad9b4f1e5f0f8a481862ac640b9320245ab07e48b33bafb",
    "k29-kvm-memo-refresh-clock-ipu-simd-scan-dac": "dbc690ddb5d46c56d7f586ba962b1a70a93bddcd236422de8f7c69290158e2f3",
    "arm-9.2.4-r2": "75244c6faaa419fecef49c698a6d61d85cb23d04604909ffabcf592bfedbe217",
}


def verified_profile(folder):
    rows = (folder / "MANIFEST").read_bytes().splitlines(keepends=True)
    stable = [row for row in rows if not row.endswith(b"  provenance\n")]
    if hashlib.sha256(b"".join(sorted(stable))).hexdigest() != PROFILE_DIGESTS[folder.name]:
        return False
    expected = list(stable)
    if folder.name.startswith("k29-"):
        expected.append(f"{sha256(folder / 'provenance')}  provenance\n".encode())
    return sorted(rows) == sorted(expected) and subprocess.run(
        ["sha256sum", "--check", "--strict", "--quiet", "-"],
        input=b"".join(rows), cwd=folder, capture_output=True).returncode == 0


def snapshot():
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    files = {str(p.relative_to(ROOT)): sha256(p) for p in (ROOT / "lab").rglob("*")
             if p.is_file() and "__pycache__" not in p.parts}
    return revision, files


def recordings(full):
    for profile in PROFILE_DIGESTS:
        yield profile, lambda p=profile: verified_profile(LINUX / "bin" / p)
    for run, count, continuous in (("L004", 174, True), ("L006", 269, False), ("L008", 114, False),
                                   ("L011", 328, True), ("L072", 700, True), ("L078", 363, False)):
        def display(path=RUNS / run, n=count, expected=continuous):
            scan = analyze.measure(path)
            return (n == scan["valid"] == scan["presented"] and scan["last"]["resets"] == 0
                    and scan["continuous_a1"] is expected)
        yield f"{run} A1", display
    for sample, visible in (("actual", True), ("primary", False)):
        def needles(path=RUNS / "L001" / (sample + ".bgrx"), expected=visible):
            values = dials.read(capture.decode(path))
            if not expected:
                return all(v is None for v in values.values())
            return values["kmh"]["reading"] < 1 and values["rpm"]["reading"] in ("OFF", 2.8)
        yield f"L001 {sample}", needles
    yield "L011 paired ACK", lambda: sync.analyze(RUNS / "L011")["heartbeat_pairs"]["both_acked"] == 65
    def late_response():
        report = sync.analyze(RUNS / "L078")
        return (not report["confirmed_changes"] and
                [(r["context"], r.get("status_code"), r["uart"]["status"]) for r in report["rudi"]["requests"]] ==
                [(32, 200, "response_after_200"), (176, 200, "missing_response")])

    yield "L078 late response", late_response
    yield "L078 unbracketed CSI", lambda: timebase.measure(RUNS / "L078")["csi"]["status"] == "FAIL"
    def vector_path():
        from collections import Counter

        trial = RUNS / "L098"
        command = json.loads((trial / "run.json").read_bytes())["command"]
        samples: list[bytes] = []
        latches, costs, issues = performance.profile(trial / "qemu.log", samples)
        verified = performance.pixel8_evidence("verify", command, samples, issues, costs, latches)
        if (issues or verified["status"] != "VERIFIED" or verified["cost_matches"] != 14
                or verified["compared_pixels_min"] != 372_464_704):
            return False
        impossible = [samples[0].replace(b"blocks=11419 ", b"blocks=11551 "), *samples[1:]]
        too_early = [s.replace(b"draw=1024 ", b"draw=257 ") for s in samples]
        tail = [*samples[:-1], samples[-1].replace(b"blocks=46558088 ", b"blocks=1000000000 ")]
        unbounded = [*samples[:-1], samples[-1].replace(b"draw=88492 ", b"draw=8888888 ")]
        for records in ([], samples[1:], samples + [b"APL pixel8 mismatch\n"], impossible, too_early, tail, unbounded):
            rejected = performance.pixel8_evidence("verify", command, records, Counter(), costs, latches)
            if rejected["status"] != "INVALID" or rejected["compared_pixels_min"] is not None:
                return False
        partial = dict(costs)
        partial[5] = costs[5]._replace(parallel_draws=costs[6].parallel_draws, parallel_pixels=None)
        broken: Counter[str] = Counter()
        conflict = performance.pixel8_evidence("verify", command, samples, broken, partial, latches)
        if conflict["status"] != "INVALID" or not broken["pixel8_path_disagrees"] or conflict["cost_matches"] != 13:
            return False
        return performance.pixel8_evidence("use", command, samples, Counter(), costs, latches)["status"] == "INVALID"

    yield "L098 vector path verified against scalar output", vector_path

    def serial_path():
        from collections import Counter

        command = ["-device", "apollo-500,x-pixel8=1,x-serial8=on"]
        costs = {1: performance.Draw("1234abcd", 16, 1, 0, 0, 0),
                 2: performance.Draw("1234abcd", 96, 1, 0, 1, 96)}
        latches = [performance.Latch(1, 1, 2, 112, "1234abcd", 2),
                   performance.Latch(2, 2, 260, 128, "1234abcd", 260)]
        marker = b"APL serial8 mode=1 draws=1 blocks=2 draw=1 ps=1234abcd\n"
        tail = b"APL serial8 mode=1 draws=2 blocks=4 draw=260 ps=1234abcd\n"
        for rows, expected in (([marker, tail], 32), ([marker.replace(b"draw=1 ", b"draw=2 ")], None),
                               ([marker, tail.replace(b"blocks=4 ", b"blocks=5 ")], None)):
            result = performance.vector_evidence("serial8", "verify", command, rows, Counter(),
                                                 costs, latches, enabled="True")
            if result["compared_pixels_min"] != expected or (result["status"] == "INVALID") != (expected is None):
                return False
        return True

    yield "Synthetic serial SIMD excludes parallel work through the final latch", serial_path

    def milestones():
        rows = json.loads((ROOT / status.SOURCE).read_bytes())
        if any(status.problems(rows)) or (ROOT / status.PAGE).read_text() != status.render(rows):
            return False
        # Each change to one proven milestone must be refused.
        changes: tuple[dict, ...] = (
            {"evidence": ["docs/absent.json"]}, {"evidence": ["/etc/hostname"]}, {"evidence": []},
            {"state": "OK"}, {"state": "PARTIAL"}, {"blocker": "Open"}, {"accelerator": None},
            {"date": "28/12/2026"}, {"id": "M02"},
        )
        return all(any(status.problems([dict(rows[0], **change), *rows[1:]])) for change in changes)

    yield "M01–M60 evidence, rules and rendered page", milestones
    if full:
        def commands():
            trial = proof.analyze(RUNS / "L072")
            return (trial["p57"] == "PASS" and trial["verified_latches"] == 700
                    and len(trial["commands"]) == 5 and not trial["unverified_latches"])

        def transport():
            trial = video_audit.analyze(RUNS / "L078")
            video = trial["video_dma"]
            periods = trial["video_periods"]
            return (trial["band_archive"]["verified"] == 3604 and video["total"] == 230
                    and [(p["dma"], p["video_dma"], p["credited_wrappers"]) for p in periods]
                    == [(240, 0, 0), (1460, 230, 227)]
                    and [(p["first_capture_since_start_us"], p["first_wrapper_us"], p["first_credited_us"])
                         for p in periods] == [(None, None, None), (209902985, 210292090, 210292090)]
                    and video["saved_rasters"] == 30 and video["missing_rasters"] == 0
                    and trial["status"] == "unverified" and trial["session"]["bound"]
                    and not trial["matches"] and not trial["passed"])

        def intervals():
            # The longest video and display stretches need not overlap each other.
            streams = {"video": [0, 1, 2, 3, 7, 8], "display": [0, 1, 2, 6, 7, 8, 9, 10]}
            for bounds, wanted in ((None, (0, 2)), ((4, 10), (7, 8)), ((3, 7), None)):
                span = analyze.common_window(streams, limit_us=1, bounds=bounds)
                if (span and (span["first_us"], span["last_us"])) != wanted:
                    return False
            for name, expected in (("L078", "FAIL"), ("L079", "PASS")):
                root = RUNS / name
                scan = analyze.measure(root)
                events = retention.timeline(root)
                whole = analyze.continuity(root, scan, events, 180)
                portion = analyze.interval(root, scan, events, 180, whole)
                if whole["status"] != "FAIL" or portion["status"] != expected:
                    return False
            return (portion["dma_pages"] == 2_057_400 and portion["window"]["span_us"] == 537_621_479
                    and analyze.interval(root, scan, events, 540, whole)["status"] == "FAIL")

        def partial_stereo():
            import pcm
            from listen_audit import digital_match

            recording = LINUX / "qa" / "L085-pcm-lk17-1" / "sink.wav"
            original = recording.read_bytes()
            name = "TRACK07.WAV"
            result = pcm.verify(original, expected=name)
            source = pcm.load_wavs()[name]
            if not result["passed"] or not digital_match(source, original, result)["exact"]:
                return False
            start, end = result["observed"]["capture"]
            remainder = (end - start) % pcm.BLOCK
            modified = bytearray(original)
            tail = pcm._pcm(modified)[end-remainder:end]
            tail[:] = tail[:, ::-1]
            negative = pcm.verify(bytes(modified), expected=name)
            return (remainder == 640 and negative.get("reason") == "channel_disagreement"
                    and not digital_match(source, bytes(modified), result)["exact"])

        def paired_motion():
            from pathlib import Path
            from tempfile import TemporaryDirectory
            import central_measure
            import dual_display

            root = RUNS / "L123"
            source = LINUX / "qa" / "L123-paired1.json"
            original = dual_display.analyze(root, central_report=source)
            if not original["passed"] or original["concurrent"]["on_urban"]["first"] != 265:
                return False
            # With only these two observations the USB click remains real, but
            # the tachometer has already stopped before the first retained crop.
            data = json.loads(source.read_bytes())
            data["samples"] = [data["samples"][i] for i in (0, 22, 29)]
            if not central_measure.summarize(data):
                return False
            with TemporaryDirectory() as tmp:
                reduced = Path(tmp) / "samples.json"
                reduced.write_text(json.dumps(data))
                trial = dual_display.analyze(root, central_report=reduced)
            return (trial["status"] == "insufficient" and trial["click_result"]["passed"]
                    and trial["concurrent"]["command_verified"] and not trial["concurrent"]["passed"])

        def display_context():
            path = RUNS / "L123"
            rows = list(map(json.loads, (path / "rudi-browser.jsonl").read_text().splitlines()))
            click, = (r for r in map(json.loads, (path / "browser.jsonl").read_text().splitlines())
                      if r["event"] == "click" and r["menu"] == "BC")
            window = click["requested_us"], click["host_us"] + 4_200_000, 176
            result = sync.display_observation(rows, *window)
            if result["status"] != "observed" or (result["sent"], result["received"]) != (2, 3):
                return False
            earlier, = (r for r in rows if r.get("path") == "/kombidisplayresponses"
                        and r.get("context") == 32 and r.get("statusCode") == 200)
            delayed = [dict(earlier, host_us=r["host_us"]) if r["host_us"] == result["response_us"] else r
                       for r in rows]
            accepted, = (r["host_us"] for r in rows if r.get("requestId") == 16 and r.get("statusCode") == 201)
            premature = [dict(r, host_us=accepted - 1) if r.get("requestId") == 16
                         and r["type"] == "actionCompleted" else r for r in rows]
            return (sync.display_observation(delayed, *window)["status"] == "context_mismatch"
                    and sync.display_observation(premature, *window)["status"] == "uncertain_insert")

        yield "L123 late Audio reply during BC", display_context
        yield "L123 movement after optical confirmation", paired_motion
        yield "L085 final stereo block", partial_stereo
        yield "L072 P57", commands
        yield "L078 CSI without A1 insertion", transport
        yield "Sustained interval vs full boot", intervals


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--full", action="store_true", help="Check all input latches and video captures")
    args = parser.parse_args()
    revision, files = snapshot()
    results = []
    for name, run in recordings(args.full):
        row = dict(fullName=name, status="failed")
        try:
            if run():
                row["status"] = "passed"
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
            row["failureMessages"] = [str(error)]
        results.append(row)
    current, after = snapshot()
    if files != after:
        results.append(dict(fullName="Stable lab sources throughout execution", status="failed"))
    print(json.dumps(dict(git=revision, end_git=current, code=files, unchanged=files == after,
                          testResults=[dict(name="linux-bench", assertionResults=results)]),
                     indent=2))
    raise SystemExit(any(row["status"] != "passed" for row in results))
