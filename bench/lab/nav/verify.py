#!/usr/bin/env python3
"""Recheck one finished GNAV run offline. Never replace the bench verdict."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(1, str(HERE.parent))
import bench
import plane_movie
import retention
import audit
import export
import film
import navigation_session as nav

PIN = json.loads((HERE / "manifest").read_bytes())


def snapshot(run):
    # Closed GNAV runs are flat and include two BAP wire logs (*.bin).
    # Inspect their metadata only. Never import them into an evidence archive.
    state = {run: retention.stamp(run.stat())}
    for path in run.iterdir():
        info = path.lstat()
        retention.check_regular(info, path)
        state[path] = retention.stamp(info)
    return state


def check_profile(run):
    retention.check_run(run)
    settings = film.get(run / "experiment.json")
    args = settings["args"]
    assert args["name"] == run.name and args["mmi_peer"] == "navigation" and args["accel"] == "tcg"
    assert all(args[k] == "True" for k in ("bap_nodes", "standalone", "confirm_plane", "input"))
    assert film.get(run / "x86.json")["accel"] == "tcg"
    assert film.get(run / "boot-files.json")["stage.initrd"] == PIN["stage_initrd"]
    code = hashlib.sha256(json.dumps(settings["code"], sort_keys=True).encode()).hexdigest()
    movie = args.get("nav_bench_film", "None") != "None"
    recovery = code == PIN["recover_code"]
    expected = ("film_code", "recover_code") if movie else ("map_code",)
    if code not in {PIN[key] for key in expected}:
        raise ValueError("Unexpected lab/ revision")
    assert recovery == (run / "movie-gaps.json").exists(), "Missing or unexpected SPI recovery log"
    assert movie == (run / "movie.json").is_file(), "Missing or unexpected movie log"
    if movie:
        assert args["nav_drive"] == "False" and args["nav_fsg"] == "0"
    plane_movie.publications(run)
    return movie, recovery


def recovery_stats(run, report, origin, rows):
    """Keep the request, transport and A1 attribution separate for each resumed segment."""
    gaps = report.get("interruptions", [])
    sources = film.get(run / "cluster-source.json") if gaps else []
    result = []
    for i, gap in enumerate(gaps):
        begin, resume = gap["stop_us"], gap["resume_us"]
        end = gaps[i+1]["stop_us"] if i+1 < len(gaps) else None
        hold = [s for s in sources if s.get("video_source") == "OPEN-MAP" and s["sent_us"] >= begin
                and (resume is None or s["sent_us"] < resume)]
        offers = {o["id"] for o in report["offers"] if resume is not None and o["when_us"] + origin >= resume
                  and (end is None or o["when_us"] + origin < end)}
        visible = [r for r in report["verified"] if r["video_id"] in offers]
        partial = [r for r in rows if r["video_id"] in offers and r["chain"] == "wire+pixels"]
        result.append(dict(pending=gap["pending"], hold_us=resume-begin if resume is not None else None,
                           map_offers=len(hold), resumed_film_offers=len(offers), full=len(visible),
                           wire_and_pixels_only=len(partial),
                           first_verified_frame=visible[0]["frame"] if visible else None))
    return result


def film_stats(report, rows):
    gaps = report.get("interruptions", [])
    stats = dict(offers=report["offered"], spi_ack=report["ack"], raw_speed_zero=report["speed_raw_zero"],
                 stop=report["video"]["stop"], publications=len(rows), full=len(report["verified"]),
                 interruptions=gaps, resumed=sum(gap["resume_us"] is not None for gap in gaps))
    if len(rows) < 2:
        return stats
    clip = report["clip"]
    assert len(rows) == clip["sampled"] and rows[-1]["pts_us"] == clip["span"] > 0
    film_rows = [r for r in rows if r["chain"] != "map"]
    rpm = [r["rpm_visual"] for r in film_rows if r["rpm_visual"] != ""]
    speed = [r["kmh_visual"] for r in film_rows if r["kmh_visual"] != ""]
    pairs = [(a, b) for a, b in zip(rows, rows[1:]) if "map" not in (a["chain"], b["chain"])]
    changes = sum(a["video_id"] != b["video_id"] for a, b in pairs)
    file_changes = sum(a["source_index"] != b["source_index"] for a, b in pairs)
    return dict(**stats, map_samples=len(rows) - len(film_rows),
                wire_and_pixels_only=len(film_rows) - clip["verified"], distinct_ids=len({r["video_id"] for r in film_rows}),
                distinct_source_frames=len({r["source_index"] for r in film_rows}), duration_us=clip["span"],
                pauses_gt_2500ms=len(clip["k28_pauses"]), pause_us=clip["span"] - clip["active_us"],
                id_changes=changes, id_hz=round(changes * 1e6 / clip["span"], 5),
                source_changes=file_changes, source_hz=round(file_changes * 1e6 / clip["span"], 5),
                sampled_hz=round((len(rows)-1) * 1e6 / clip["span"], 5),
                rpm_commands=sorted({r["rpm_ack"] for r in film_rows}),
                rpm_visual_range=[min(rpm), max(rpm)] if rpm else [],
                kmh_visual_range=[min(speed), max(speed)] if speed else [])


def check_maps(run, qualified):
    """Rebuild the CSI image from the route state, including the original two-row marker."""
    sources = film.get(run / "cluster-source.json")
    maps = [r for r in qualified if sources[r["seq"] - 1]["video_source"] == "OPEN-MAP"]
    if not maps:
        return []
    with (run / "navigation.jsonl").open() as stream:
        states = {q["capture"]: q for q in map(json.loads, stream)}
    renderer = nav.MapRenderer(nav.Route(nav.OpenMap()))
    for row in maps:
        state = states[row["route_capture"]]
        raw = nav.bgrx(renderer.draw(state, state["style"]))
        assert audit.sha(nav.mark(raw, row["marker"])) == row["video_sha"], row["frame"]
    return maps


def assess(run, include_map=False):
    movie, recovery = check_profile(run)
    if include_map and not movie:
        raise ValueError("--include-map requires a film run")
    x = audit.audit(run)
    states = {k: film.get(run / (k + ".json")) for k in ("capture", "composite", "rendering")}
    gates = {k: dict(passed=v["passed"], failures=v.get("failures", [])) for k, v in states.items()}
    linked = (not any(x["uart"]["errors"]) and x["navi_id2"] and x["navi_id3"] and x["heartbeats"]
              and {"0x1", "0x2"} <= {q["fct"] for q in x["bap"] if q["event"] == "status"})
    qualified = [r for r in x["a1"] if r.get("matched") and r["fsg"] == r["fsg_read"] == 0]
    alerts = [r for r in x["a1"] if r["text"] and r["fsg"] == r["fsg_read"] == 3]
    args = x["args"]
    maps = check_maps(run, qualified)
    summary = dict(run=run.name, category="HYBRID", input="SIMULATED", clock="CLOCK_MONOTONIC",
                   revision=x["revision"], gates=gates, all_gates_passed=all(v["passed"] for v in gates.values()),
                   linked=bool(linked), id2=x["navi_id2"], id3=x["navi_id3"], dma_crc=x["video_dma_crc"],
                   fresh_uploads=x["fresh_uploads"], alerts=x["summary"]["alert"], alerts_fsg_03=len(alerts),
                   matched=len(qualified), reconstructed_maps=len(maps))
    files = {f"{run.name}.json": x}
    rows = []
    selected = maps
    local = bool(linked and x["summary"]["adjacent"] and len(maps) == len(qualified) >= 2)
    if movie:
        summary["profile"] = "recover" if recovery else "film"
        report, rows = film.assess(run, HERE / "source.mkv", x)
        files[f"{run.name}-film.json"] = report
        indices = {r["video_id"] for r in report["verified"]}
        selected = [r for r in qualified if r["marker"] in indices]
        lead = [r for r in maps if selected and r["sample_us"] < selected[0]["sample_us"]]
        stats = summary["film"] = film_stats(report, rows)
        if recovery:
            stats["segments"] = recovery_stats(run, report, x["origin"], rows)
        summary["map_before_film"] = len(lead)
        if include_map:
            if selected and not lead:
                raise ValueError("No attributed map before the film")
            selected = lead + selected
        local = False
        if len(rows) > 1:
            rpm = stats["rpm_visual_range"]
            local = bool(linked and lead and stats["stop"] is None and stats["source_changes"] and
                         stats["resumed"] == len(stats["interruptions"]) and
                         len(indices) > 1 and len(stats["rpm_commands"]) > 1 and rpm and rpm[1] > rpm[0]
                         and all(q["digits_unique"] for q in report["verified"]))
    elif args["nav_normal_after"] != "0":
        summary["profile"] = "map"
        transitions = [q["host_us"] - x["origin"] for q in x["bap"] if q["event"] == "indication"
                       and q["fct"] == "0xf" and q["data"] == "00"]
        local = bool(local and len(transitions) == 1 and alerts and
                     alerts[0]["latch_us"] < transitions[0] <= qualified[0]["latch_us"])
        if local:
            summary["indication_to_latch_us"] = qualified[0]["latch_us"] - transitions[0]
            summary["indication_to_sample_us"] = qualified[0]["sample_us"] - transitions[0]
            selected = alerts + maps
    elif args["nav_fsg"] == "3":
        summary["profile"] = "waiting"
        selected = alerts
        local = bool(linked and alerts and x["summary"]["alert_uploads"] and not x["summary"]["matched"])
    elif args["nav_drive"] == "True":
        summary["profile"] = "drive"
        local = bool(local and any(r["speed_kmh"] > 0 for r in qualified)
                     and len({r["turn_m"] for r in qualified}) > 1)
    else:
        summary["profile"] = "ready"
        local = local and not alerts
    summary["local_observation"] = local
    return summary, files, rows, selected


def write(run, output, summary, files, rows, selected, record, before):
    output = output.resolve()
    if output.is_relative_to(run) or output.is_relative_to(HERE.parents[2] / "audi-a3-cells"):
        raise ValueError("Keep the export outside the run and existing cells")
    if os.path.lexists(output):
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        work = Path(tmp) / "verified"
        work.mkdir(mode=0o700)
        for name, data in files.items():
            bench.save(work / name, data)
        if rows:
            with (work / f"{run.name}-ledger.csv").open("x", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
                writer.writeheader()
                writer.writerows(rows)
        if record and len(selected) < 2:
            summary["recording_skipped"] = "Insufficient confirmed samples for a recording"
            summary["local_observation"] = False
        elif record:
            frames = [r["frame"] for r in selected]
            keep = {frames[0], frames[len(frames)//2], frames[-1]}
            pts = export.export(run, work, frames[0], frames[-1], keep)
            summary["vfr"] = dict(first=frames[0], last=frames[-1], count=len(pts), duration_us=pts[-1]["pts_us"])
            if rows:
                film_pts = pts[-len(rows):]
                offset = summary["vfr"]["ledger_offset_us"] = film_pts[0]["pts_us"]
                assert [(q["frame"], q["pts_us"] - offset) for q in film_pts] == [(q["frame"], q["pts_us"]) for q in rows]
        bench.save(work / "summary.json", summary)
        with (work / "SHA256SUMS").open("x") as stream:
            for path in sorted(work.iterdir()):
                if path.name != "SHA256SUMS":
                    print(bench.sha256(path), path.name, sep="  ", file=stream)
        if before != snapshot(run):
            raise RuntimeError("Run changed during export")
        work.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--out", type=Path, help="New folder for reports and checksums")
    parser.add_argument("--record", action="store_true", help="Also encode every A1 publication in the selected span")
    parser.add_argument("--include-map", action="store_true", help="Start a film recording at the first verified map")
    args = parser.parse_args()
    if not __debug__ or (args.record and not args.out) or (args.include_map and not args.record):
        parser.error("Use enabled assertions and specify --out for --record")
    run = args.run.resolve(strict=True)
    start = snapshot(run)
    summary, files, rows, selected = assess(run, args.include_map)
    if args.out:
        write(run, args.out, summary, files, rows, selected, args.record, start)
    if start != snapshot(run):
        raise RuntimeError("Run changed during verification")
    print(json.dumps(summary, indent=2))
    return 0 if summary["local_observation"] and summary["all_gates_passed"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (AssertionError, KeyError, ValueError, OSError, RuntimeError) as error:
        print(f"GNAV verification failed: {error or type(error).__name__}", file=sys.stderr)
        raise SystemExit(2)
