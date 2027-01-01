"""Audit changed pixels and export the two local LIVI windows on their monotonic clock."""
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import math
import os
import re
import subprocess as sp
import tempfile
import time
import wave

from . import session
from .build import require, digest

SCREENS = ("main", "cluster")
NS = 1_000_000_000


def rows(file):
    if file.exists():
        with file.open("rb") as stream:
            for line in stream:
                if line.endswith(b"\n"):
                    yield json.loads(line)


def stats(values):
    data = sorted(values)
    if not data:
        return None
    return dict(n=len(data), p50=round(data[(len(data)-1)//2], 3),
                p95=round(data[math.ceil(.95*len(data))-1], 3), max=round(data[-1], 3),
                over_100ms=sum(v > 100 for v in data))


def timing(stream, begin_ns, end_ns):
    times = [r["sample_ns"] for r in stream]
    gaps = [(b-a)/1e6 for a, b in zip(times, times[1:])]
    require(all(g > 0 for g in gaps), "Non-monotonic frame times")
    require(all(a["sha256"] != b["sha256"] for a, b in zip(stream, stream[1:])), "Duplicate capture")
    return dict(changes=len(times), changes_s=round(len(times)*NS/(end_ns-begin_ns), 3),
                distinct_hashes=len({r["sha256"] for r in stream}), gaps_ms=stats(gaps),
                local_publish_ms=stats((r["published_ns"]-r["sample_ns"])/1e6 for r in stream))


def report(run=None, export=False):
    if run is None:
        row = session.identity()
        require(row is not None, "No local session")
        run = row["run"]
    require(re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", run), "Unexpected run id")
    folder = session.SESSIONS / run
    info = session.file_json(folder / "manifest.json")
    require(info["run"] == run and info["external_network"] is False, "Unexpected manifest")
    data = folder / "data"
    events = list(rows(data / "events.jsonl"))
    exits = session.file_json(data / "exit.json") if (data / "exit.json").exists() else None
    require(events, "Missing events")
    begin = events[0]["ns"]
    end = events[-1]["ns"] if exits else time.monotonic_ns()
    frames = {name: [] for name in SCREENS}
    for r in rows(data / "frames.jsonl"):
        stream = frames[r["screen"]]
        require(r["seq"] == len(stream)+1 and 0 < r["sample_ns"] <= r["published_ns"], "Invalid frame")
        stream.append(r)
    duration = end - begin
    require(duration > 0, "Invalid session times")
    readback = [r for r in events if r["event"] == "readback"]
    sends = [(r["ack_ns"]-r["start_ns"])/1e6 for r in rows(data / "feed.jsonl")]
    out = dict(run=run, path=str(data), source=info["source"], renderer=info["renderer"],
               revision=info["revision"], iphone=False, duration_s=round(duration/NS, 3),
               exits=exits, vss_ack_ms=stats(sends), calls=len(readback),
               partial_reads=sum(len(r.get("partial", [])) for r in readback),
               readback_ms=stats(r["read_ns"]/1e6 for r in readback if "read_ns" in r),
               verified=sum(r["total"]-len(r["different"]) for r in readback),
               mismatches=sum(len(r["different"]) for r in readback),
               errors=[r for r in events if r["event"] in ("response_lost", "command_failed", "readback_unavailable")],
               scenarios=[r["name"] for r in events if r["event"] == "scenario"],
               screenshots=sorted(r["file"] for r in events if r["event"] == "snapshot"),
               windows={name: timing(stream, begin, end) for name, stream in frames.items()})
    if exits:
        out["ok"] = (all(c == 0 for c in exits.values()) and not out["errors"]
                     and not out["mismatches"] and bool(readback) and all(frames.values()))
    if (data / "audio.jsonl").exists():
        out["monitor"] = list(rows(data / "audio.jsonl"))[-1]
    if export:
        require(info["record"] and exits is not None, "Need a stopped --record session")
        out["video"] = movie(data, frames, info["width"])
    if exits:
        result = folder / "report.json"
        if not export and (data / "video.json").exists():
            out["video"] = session.file_json(data / "video.json")
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
            tmp.write(session.encode(out))
        os.replace(tmp.name, result)
    return out


def _hybrid_packets(path):
    base = ["ffprobe", "-v", "error", "-of", "json"]
    video = json.loads(sp.check_output([*base, "-select_streams", "v:0", "-show_data_hash", "sha256",
        "-show_entries", "packet=pts,duration,data_hash:stream=codec_name,time_base,start_pts,duration_ts",
        str(path)], timeout=180))
    audio = json.loads(sp.check_output([*base, "-select_streams", "a:0", "-show_entries",
        "stream=codec_name,time_base,start_pts,duration_ts", str(path)], timeout=60))["streams"]
    require(len(audio) == 1 and audio[0]["codec_name"] == "aac" and audio[0]["time_base"] == "1/48000"
            and audio[0]["start_pts"] == 0, "Expected an aligned AAC stream")
    require(all(p["duration"] > 0 and re.fullmatch("SHA256:[a-f0-9]{64}", p["data_hash"])
                for p in video["packets"]), "Incomplete video packet evidence")
    return video, audio[0]["duration_ts"]


def sync_audio(run):
    """Make a second copy for old negative-offset exports. Preserve even failed guest verdicts."""
    require(run and re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", run), "Provide --run with a closed session id")
    parent = session.SESSIONS / run
    data = parent / "data"
    require(data.resolve(strict=True) == data and (data / "exit.json").is_file(), "Session not closed")
    info = session.file_json(parent / "manifest.json")
    old = session.file_json(data / "hybrid.json")
    source, monitor = data / "hybrid.mp4", data / "audi.wav"
    require(info["run"] == old["audi"]["livi"] == run and info["external_network"] is False
            and info["source"] == "SIMULATED" and info["record"] is True and old["iphone"] is False
            and old["audi"]["iphone"] is False and old["path"] == str(source) and old["composite"] is True
            and old["audi"]["run"] in (info.get("a1_run"), info.get("road_run"))
            and old["monitor_offset_s"] < 0 and digest(source) == old["sha256"], "Unexpected hybrid source")
    end = old["end_us"]
    start = next(rows(data / "audio.jsonl"), {})
    require(start.get("rate") == 48000 and 0 < start["frames"] <= 48000, "Invalid monitor start")
    offset = (start["ns"] - old["start_ns"])/NS - start["frames"]/48000
    skip, count = round(-offset * 48000), round(end * 48000 / 1e6)
    with wave.open(str(monitor)) as track:
        require((track.getframerate(), track.getnchannels(), track.getsampwidth()) == (48000, 2, 2)
                and round(offset, 6) == old["monitor_offset_s"] and 0 < skip < skip+count <= track.getnframes()
                == old["audio_samples"], "Incomplete original PCM or monitoring clock")
    video, before = _hybrid_packets(source)
    require(video["streams"] == [dict(codec_name="h264", time_base="1/1000000", start_pts=0, duration_ts=end)]
            and len(video["packets"]) == old["verified_pts"] and 0 < before < count,
            "Expected a shortened track with an intact video")
    target, ledger = data / "hybrid-sync.mp4", data / "hybrid-sync.json"
    hashes = {p.name: digest(p) for p in (monitor, data / "audio.jsonl", data / "hybrid.json", source)}
    with tempfile.TemporaryDirectory(dir=data) as tmp:
        candidate = Path(tmp) / target.name
        existing = ledger.exists()
        if existing:
            candidate = target
        else:
            require(not os.path.lexists(target), "Existing movie without proof")
            sp.run(["ffmpeg", "-v", "error", "-n", "-nostdin", "-i", str(source),
                    "-ss", f"{skip/48000:.6f}", "-i", str(monitor), "-map", "1:a:0", "-map", "0:v:0",
                    "-c:a", "aac", "-b:a", "192k", "-c:v", "copy", "-movie_timescale", "1000000",
                    "-video_track_timescale", "1000000", "-movflags", "+faststart", "-t", f"{end/1e6:.6f}",
                    str(candidate)], check=True, timeout=600)
        copied, length = _hybrid_packets(candidate)
        require(copied == video and length == count, "Changed video payload, timeline or audio duration")
        require(hashes[source.name] == old["sha256"] and all(digest(data / k) == v for k, v in hashes.items()),
                "A source changed during export")
        result = dict(path=str(target), sha256=digest(candidate), originals=hashes, audi=old["audi"],
                      iphone=False, pcm_skip=skip, rate=48000, audio_before=before, audio_after=length,
                      verified_packets=len(video["packets"]), end_us=end, video_unchanged=True)
        if existing:
            require(session.file_json(ledger) == result, "The recovery proof or movie changed")
        else:
            os.link(candidate, target)
            with ledger.open("xb") as f:
                f.write(session.encode(result))
        return result


def movie(data, frames, width, *, a1=None):
    """Emit one composite only when either input changed. Never manufacture a refresh cadence."""
    target = data / ("hybrid.mp4" if a1 else "paired.mp4")
    ledger = data / ("hybrid.json" if a1 else "video.json")
    if ledger.exists():
        result = session.file_json(ledger)
        require(digest(target) == result["sha256"], "Movie was modified")
        if a1:
            require(result.get("audi") == a1["origin"], "A1 source changed")
        return result
    require(not target.exists(), "Movie has no valid ledger")
    info = session.file_json(data.parent / "manifest.json")
    limit = info.get("frame_budget", 7200 if info.get("a1_cell") else 3600)
    cutoff = min((v[limit]["sample_ns"] for k, v in frames.items()
                  if k != "a1" and len(v) > limit), default=2**63)
    if a1:
        cutoff = min(cutoff, a1["until_us"] * 1000)
    first = max(stream[0]["sample_ns"] for stream in frames.values())
    require(first < cutoff, "No overlap between recorded displays")
    commands = ["ffmpeg", "-v", "error", "-n", "-nostdin", "-filter_complex_threads", "4"]
    expected = set()
    counts = {}
    with tempfile.TemporaryDirectory(dir=data, prefix="movie-") as work:
        root = Path(work)
        for name, stream in frames.items():
            items = [r for r in stream if r["sample_ns"] < cutoff]
            items = [max((r for r in items if r["sample_ns"] <= first), key=lambda r: r["seq"])] + [
                r for r in items if r["sample_ns"] > first]
            counts[name] = len(items)
            times = [max(0, (r["sample_ns"]-first)//1000) for r in items]
            expected.update(times)
            with (root / (name + ".ffconcat")).open("x") as f:
                print("ffconcat version 1.0", file=f)
                for i, r in enumerate(items):
                    if name == "a1":
                        from lab import plane_movie
                        key = r["sha256"]
                        raw = plane_movie.checked(a1["files"][key], key)
                        file = plane_movie.proof.save_png(root, r["seq"], raw)
                    else:
                        file = f'../images/{name}-{r["seq"]:05d}.jpg'
                        src = root / file
                        require(src.stat().st_size == r["bytes"] and digest(src) == r["jpeg_sha256"], "Changed JPEG")
                    print("file " + file, "option framerate 1000000", sep="\n", file=f)
                    if i+1 < len(times):
                        print(f"duration {(times[i+1]-times[i])/1e6:.6f}", file=f)
            commands.extend(["-threads", "2", "-f", "concat", "-safe", "0", "-i", name+".ffconcat"])
        audio = list(rows(data / "audio.jsonl"))
        end = (cutoff-first)//1000 if a1 else max(expected)+1
        title = "Audi A3 | LIVI NATIVE | SIMULATED"
        result = dict(path=str(target), inputs=counts, timestamp="monotonic_us", start_ns=first,
                      record_limited=cutoff < (a1["until_us"] * 1000 if a1 else 2**63),
                      composite=True, iphone=False)
        if a1:
            title = "HYBRID | J285 A1 + LIVI Main | SIMULATED | " + a1["origin"]["run"]
            if not a1["origin"]["passed"]:
                title += " | DIAGNOSTIC"
            result.update(audi=a1["origin"], end_us=end, left="J285 A1", right="LIVI Main",
                          scope="Host publication and window sample times. No common decoder or iPhone.")
        if audio and (data / "audi.wav").exists():
            with wave.open(str(data / "audi.wav")) as track:
                require((track.getframerate(), track.getnchannels(), track.getsampwidth()) == (48000, 2, 2),
                        "Unexpected monitor format")
                result["audio_samples"] = track.getnframes()
            offset = (audio[0]["ns"] - first)/NS - audio[0]["frames"]/audio[0]["rate"]
            result["monitor_offset_s"] = round(offset, 6)
            result["audio_end_s"] = round(offset + result["audio_samples"]/48000, 6)
            if offset < 0:
                # Seek the PCM input so MP4 edits cannot shorten the -t window a second time.
                skip = round(-offset * 48000)
                commands.extend(["-ss", f"{skip/48000:.6f}", "-i", "../audi.wav",
                                 "-movie_timescale", "1000000"])
            else:
                commands.extend(["-itsoffset", f"{offset:.6f}", "-i", "../audi.wav"])
            commands.extend(["-map", "2:a", "-c:a", "aac", "-b:a", "192k"])
        hold = max(1, end-max(expected))
        final = f"setts=duration='if(eq(N,{len(expected)-1}),{hold},DURATION)'"
        commands.extend(["-filter_complex", "[0:v][1:v]hstack=inputs=2[v]", "-map", "[v]",
                         "-fps_mode:v", "passthrough", "-enc_time_base:v", "1:1000000", "-video_track_timescale", "1000000",
                         "-c:v", "libx264", "-threads", "8", "-preset", "veryfast", "-bf", "0", "-crf", "15",
                         "-pix_fmt", "yuv420p", "-x264-params", "fps=30/1:force-cfr=0", "-bsf:v", final,
                         "-movflags", "+faststart", "-t", f"{end/1e6:.6f}", "-metadata", "title=" + title, "paired.mp4"])
        sp.run(commands, check=True, cwd=root, timeout=max(600, end / 1e6))
        probe = json.loads(sp.check_output(["ffprobe", "-v", "error", "-select_streams", "v",
                           "-show_entries", "stream=time_base,width,height:packet=pts,duration", "-of", "json",
                           str(root / "paired.mp4")], timeout=180))
        pts = [p["pts"] for p in probe["packets"]]
        require(probe["streams"] == [dict(width=1280+width, height=720, time_base="1/1000000")],
                "Incorrect movie geometry or time base")
        require(pts == sorted(expected), f"Incorrect viewing copy timeline {len(pts)} of {len(expected)}")
        require([p["duration"] for p in probe["packets"]] ==
                [b-a for a, b in zip(pts, pts[1:] + [end])], "Unexpected MP4 frame duration")
        result.update(verified_pts=len(pts), last_us=pts[-1], sha256=digest(root / "paired.mp4"))
        os.link(root / "paired.mp4", target)
        with ledger.open("xb") as f:
            f.write(session.encode(result))
        return result
