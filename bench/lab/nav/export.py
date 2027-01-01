"""Use A1 pixels for lossless PNGs and a time-faithful, lossy H.264 viewing copy."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import zlib


def export(run, output, first, last, keep):
    name = run.name
    out = output / (name + ".mp4")
    rows = json.loads((run / "published.json").read_bytes())
    paths = {}
    for q in rows:
        path = run / f'live-{q["frame"]:06}.bgrx.zlib'
        if path.exists():
            paths[q["sha256"]] = path
    clip = [q for q in rows if first <= q["frame"] <= last]
    assert len(clip) > 1 and clip[0]["frame"] == first and clip[-1]["frame"] == last
    times = [q["plane_sample_us"] - clip[0]["plane_sample_us"] for q in clip]
    assert all(x < y for x, y in zip(times, times[1:]))
    with tempfile.TemporaryDirectory(dir=output) as folder:
        root = Path(folder)
        indexes = {}
        cmd = ["ffmpeg", "-v", "error", "-f", "rawvideo", "-s", "1920x720", "-pix_fmt", "bgr0", "-i", "-",
               "-threads", "3", "-compression_level", "1", "-f", "image2", str(root / "%06d.png")]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as sink:
            for q in clip:
                digest = q["sha256"]
                assert q["plane"] == "A1" and digest in paths
                if digest not in indexes:
                    raw = zlib.decompress(paths[digest].read_bytes())
                    assert len(raw) == 5529600 and hashlib.sha256(raw).hexdigest() == digest
                    sink.stdin.write(raw)
                    indexes[digest] = len(indexes) + 1
            sink.stdin.close()
            assert sink.wait() == 0
        with (root / "list.ffconcat").open("x") as f:
            print("ffconcat version 1.0", file=f)
            for i, q in enumerate(clip):
                image = f'{indexes[q["sha256"]]:06d}.png'
                if q["frame"] in keep:
                    data = (root / image).read_bytes()
                    with (output / f'{name}-{q["frame"]}.png').open("xb") as target:
                        target.write(data)
                print("file", image, file=f)
                print("option framerate 1000000", file=f)
                if i < len(clip) - 1:
                    print("duration %.6f" % ((times[i+1] - times[i]) / 1e6), file=f)
        subprocess.run(["ffmpeg", "-v", "error", "-n", "-safe", "0", "-f", "concat", "-i", str(root / "list.ffconcat"),
                        "-an", "-fps_mode", "vfr", "-enc_time_base", "1:1000000", "-video_track_timescale", "1000000",
                        "-c:v", "libx264", "-threads", "6", "-bf", "0", "-crf", "14", "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", "-metadata", "title=GNAV | A1 | HYBRID | synthetic input", str(out)], check=True)
    stats = json.loads(subprocess.check_output(["ffprobe", "-loglevel", "error", "-show_entries",
                       "stream=time_base,codec_name,width,height:packet=pts:frame=pts", "-of", "json", str(out)]))
    assert stats["streams"] == [dict(codec_name="h264", width=1920, height=720, time_base="1/1000000")]
    pts = [p["pts"] for p in stats["packets_and_frames"] if p["type"] == "packet"]
    assert [p["pts"] for p in stats["packets_and_frames"] if p["type"] == "frame"] == times
    if pts != times:
        raise ValueError(f"VFR differs from plane_sample_us: {len(pts)} packets for {len(times)} publications")
    table = [dict(frame=q["frame"], pts_us=t, source_sha256=q["sha256"], sample_us=q["plane_sample_us"])
             for q, t in zip(clip, times)]
    with (output / f"{name}-pts.json").open("x") as f:
        json.dump(table, f, indent=2)
    return table
