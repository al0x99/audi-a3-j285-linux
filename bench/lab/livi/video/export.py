"""Encode exact window changes, then a standard H.264/AAC copy on their shared clock."""
from pathlib import Path
import statistics
import subprocess as sp

from movie import OUT, RATE, TEMP, WIDTHS, read, require, rows, save, sha

FFMPEG = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-filter_threads", "2",
          "-filter_complex_threads", "2"]


def audio_base(trace):
    # Packet arrival is a local observation, not a hardware presentation timestamp.
    origins = [e["ns"] - (e["frames"]*1_000_000_000 // RATE) for e in trace]
    return int(statistics.median(origins))


def vfr(path, times, end_us, lossless):
    tail = end_us - times[-1]
    require(times[0] == 0 and tail > 0 and all(a < b for a, b in zip(times, times[1:])),
            "Invalid monotonic capture timestamps")
    # Keep the last image for its recorded duration without appending another frame.
    duration = f"setts=duration=if(eq(N\\,{len(times)-1})\\,{tail}\\,NEXT_PTS-PTS)"
    return ["-fps_mode:v", "vfr", "-enc_time_base:v", "1:1000000",
            "-video_track_timescale", "1000000", "-bf", "0", "-threads:v", "5",
            "-codec:v", "libx264rgb" if lossless else "libx264", "-preset", "veryfast",
            "-crf", "0" if lossless else "15", "-pix_fmt", "rgb24" if lossless else "yuv420p",
            "-bsf:v", duration, "-movflags", "+faststart", str(path)]


def run():
    frames, trace = rows("frames.jsonl"), rows("audio.jsonl")
    start = frames[0]["sample_ns"]
    end_us = (read("capture.json")["end_ns"] - start)//1000
    union = set()
    result = dict(origin_ns=start, end_us=end_us, timescale=1_000_000, outputs={})
    for role in WIDTHS:
        stream = [r for r in frames if r["screen"] == role]
        times = [(r["sample_ns"] - start)//1000 for r in stream]
        union.update(times)
        manifest = TEMP / f"{role}.ffconcat"
        with manifest.open("x") as f:
            print("ffconcat version 1.0", file=f)
            for i, record in enumerate(stream):
                file = record["file"]
                require(file == f"{role}-{i+1:05d}.png" and (TEMP / file).is_file(),
                        "Missing temporary window capture")
                print("file " + file, "option framerate 1000000", sep="\n", file=f)
                if i+1 < len(stream):
                    print(f"duration {(times[i+1]-times[i])/1e6:.6f}", file=f)
        target = OUT / (role + ".mp4")
        cmd = FFMPEG + ["-threads", "3", "-f", "concat", "-safe", "0", "-i", str(manifest),
                        "-an"] + vfr(target, times, end_us, True)
        sp.run(cmd, check=True, timeout=100)
        result["outputs"][role] = dict(file=target.name, sha256=sha(target), changes=len(stream))
    origin = audio_base(trace)
    skip = round((start-origin)*RATE/1_000_000_000)
    require(skip >= 0, "Monitor started after the first screen sample")
    result.update(monitor_origin_ns=origin, monitor_samples_trimmed=skip)
    audio = f"atrim=start_sample={skip},asetpts=PTS-STARTPTS"
    movie = OUT / "paired.mp4"
    cmd = FFMPEG + ["-threads", "2", "-i", str(OUT / "main.mp4"), "-threads", "2",
                    "-i", str(OUT / "cluster.mp4"), "-i", str(OUT / "monitor.wav"),
                    "-filter_complex", "[0:v][1:v]hstack=inputs=2[v]", "-map", "[v]", "-map", "2:a",
                    "-af", audio, "-codec:a", "aac", "-b:a", "192k", "-t", f"{end_us/1e6:.6f}",
                    "-metadata", "title=LIVI NATIVE | SIMULATED | Zaffiro30"]
    sp.run(cmd + vfr(movie, sorted(union), end_us, False), check=True, timeout=110)
    result["outputs"]["paired"] = dict(file=movie.name, sha256=sha(movie), changes=len(union))
    save("vfr.json", result)


if __name__ == "__main__":
    run()
