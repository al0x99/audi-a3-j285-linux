"""Replay the private, timestamped display captures. No X11 or LIVI process is used."""
from collections import Counter
from fractions import Fraction
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess as sp
import wave

import numpy as np
from PIL import Image

from export import audio_base
from movie import (COUNT, FPS, H, NAME, OUT, RATE, SECONDS, TONES, VIDEO, W, WIDTHS, Y,
                   marker, read, require, rows, sha)

A02_UI = "3464a23c0727462cbd79c2ecb761672bc8508eb5adc13fa3d9e333b103096701"
NS = 1_000_000_000


def stats(values):
    data = sorted(values)
    if not data:
        return None
    return dict(n=len(data), min=round(data[0], 3), p50=round(data[(len(data)-1)//2], 3),
                p95=round(data[math.ceil(.95*len(data))-1], 3), max=round(data[-1], 3),
                over_50ms=sum(t > 50 for t in data), over_100ms=sum(t > 100 for t in data))


def gaps(times):
    return [(b-a)/1e6 for a, b in zip(times, times[1:])]


def probe(path):
    data = json.loads(sp.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=time_base,width,height,codec_name,pix_fmt:packet=pts,duration",
        "-of", "json", str(path)], timeout=15))
    require(len(data["streams"]) == 1, "Missing video stream")
    return data["streams"][0], data["packets"]


def ffmpeg(path):
    return ["ffmpeg", "-v", "error", "-nostdin", "-threads", "3", "-filter_threads", "1",
            "-i", str(path)]


def strip_ids(path):
    crop = f"crop={W}:16:0:{Y-8}"
    data = sp.check_output(ffmpeg(path) + ["-an", "-vf", crop, "-fps_mode:v", "passthrough",
                           "-pix_fmt", "rgb24", "-threads:v", "1", "-f", "rawvideo", "pipe:1"],
                           timeout=40)
    patches = np.frombuffer(data, np.uint8).reshape(-1, 16, W, 3)
    return [marker(image, Y-8)[0] for image in patches]


def check_source():
    path = OUT / VIDEO.name
    info = read("input.json")
    require(info["sha256"] == sha(path) and info["source"] == str(VIDEO)
            and info["generator_sha256"] == sha(Path(__file__).with_name("movie.py"))
            and info["tones_hz"] == list(TONES) and info["origin"] == "SIMULATED", "Input identity")
    stream, packets = probe(path)
    base = Fraction(stream["time_base"])
    require((stream["width"], stream["height"], stream["codec_name"]) == (W, H, "h264")
            and len(packets) == COUNT and all(row["pts"]*base == Fraction(i, FPS)
            and row["duration"]*base == Fraction(1, FPS) for i, row in enumerate(packets)),
            "Source must be 720p, constant 30 fps")
    require(strip_ids(path) == list(range(COUNT)), "Source timecodes did not round-trip")


def check_session(capture):
    env, events = read("environment.json"), rows("events.jsonl")
    require(env["interfaces"] == ["lo"] and env["cpu_set"] == list(range(64, 72))
            and int(env["limits"]["memory.max"]) <= 4_000_000_000
            and env["limits"]["memory.swap.max"] == "0" and env["renderer"] == "LIVI NATIVE"
            and env["input"] == "SIMULATED", "Unexpected isolation")
    ui = next(e for e in events if e["event"] == "ui")
    window = next(e for e in events if e["event"] == "windows")
    layout = window["wayland"]
    a, b = layout["LIVI"], layout["Cluster"]
    require(ui["sha256"] == A02_UI and ui["pid"] == window["ui"]
            and a["pid"] == b["pid"] != ui["pid"] and a["surface"] != b["surface"]
            and a["x"]+W <= b["x"] and a["y"] == b["y"]
            and capture["window"] == window["x11_weston"]
            and capture["weston_pid"] == next(e["pid"] for e in events if e["event"] == "weston"),
            "Unexpected native window identity")
    for role, rect in (("main", a), ("cluster", b)):
        x, y = capture["offsets"][role]
        require([capture["rect"][0]+x, capture["rect"][1]+y, WIDTHS[role], H] ==
                [rect["x"], rect["y"]+32, rect["width"], rect["height"]-32],
                "Incorrect crop")
    require([e["path"] for e in events if e["event"] == "page"] == ["/media/sources", "/media/local"],
            "Unexpected media selection")
    states = []
    for e in events:
        if e["event"] in ("before", "after", "readback", "parked"):
            v = e.get("vehicle", e["state"])
            require(float(v["Speed"]) == 0 and v["Powertrain.Transmission.SelectedGear"] == "126"
                    and v["Chassis.ParkingBrake.IsEngaged"] == "true"
                    and v["Body.Lights.Hazard.IsSignaling"] == "true", "Unexpected parked state")
            require(e.get("wayland", layout) == layout, "Surface geometry changed")
        if e["event"] == "readback":
            state = e["state"]
            require(state["URI"] == str(VIDEO) and state["Source"] == "DISK" and state["Track"] == NAME
                    and state["Cabin.Infotainment.HMI.CurrentPage"] == "/media/local"
                    and state["Duration"] == str(SECONDS*1000) and float(state["PlaybackRate"]) == 1,
                    "Unexpected playback metadata")
            states.append(int(state["Position"]))
    require(len(states) == SECONDS//2 and all(a < b for a, b in zip(states, states[1:])),
            "Playback clock stopped")
    log = (OUT / "display.log").read_text()
    for item in ("playbin3 plays file://" + str(VIDEO), "playbin3 decodes with avdec_h264",
                 "playbin3 Paused to Playing", "-> ui on screen 'cluster'", "-> ui on screen 'main'",
                 "-> video on screen 'main'", "videoshow video 1"):
        require(item in log, "Missing LIVI presentation event: " + item)
    exits = {e["name"]: e["status"] for e in events if e["event"] == "exit"}
    require(exits == {"core": 0, "weston": 0}, "Unexpected shutdown")
    pulse = [e for e in events if e["event"] == "pulse"]
    matched = sum(any(str(c["pid"]) == str(e["output_pid"]) and not c["muted"] and not c["corked"]
                      for c in e["clients"]) for e in pulse)
    return dict(parked=True, hazards=True, played_positions_ms=states, pulse_pid_matches=matched,
                pulse_checks=len(pulse), exits=exits, end_of_stream="reached the end" in log)


def check_timeline(role, times, ledger):
    meta = ledger["outputs"][role]
    path = OUT / (role + ".mp4")
    require(meta["file"] == path.name and meta["sha256"] == sha(path), "Unexpected VFR file")
    stream, packets = probe(path)
    width = WIDTHS.get(role, sum(WIDTHS.values()))
    require((stream["width"], stream["height"], stream["time_base"]) == (width, H, "1/1000000"),
            "Unexpected VFR geometry or clock")
    require([p["pts"] for p in packets] == times and meta["changes"] == len(times),
            f"{role} packet timestamps differ from measured changes")
    durations = [b-a for a, b in zip(times, times[1:]+[ledger["end_us"]])]
    require(min(durations) > 0 and [p["duration"] for p in packets] == durations,
            f"{role} packet durations differ from measured changes")
    return dict(pts_verified=len(times), distinct_durations=len(set(durations)),
                last_pts_us=times[-1], last_duration_us=durations[-1],
                gap_ms=stats(t/1000 for t in durations[:-1]))


def cluster_readings(raw):
    for center in (288, 1632):
        box = raw[290:392, center-58:center+58, :3]
        require(np.count_nonzero(box.min(axis=2) > 220) > 350, "Instrument readout missing")
    lamps = []
    for center in (416, 1504):
        box = raw[:56, center-30:center+30, :3].astype(np.int16)
        lamps.append(int(np.count_nonzero((box[:, :, 1] > 110)
                     & (box[:, :, 1]-box[:, :, 2] > 30))) > 100)
    require(lamps[0] == lamps[1], "Hazard lamps disagree")
    return lamps[0]


def check_pixels(role, changes, samples, capture):
    width = WIDTHS[role]
    cmd = ffmpeg(OUT / (role+".mp4")) + ["-an", "-fps_mode:v", "passthrough", "-pix_fmt", "bgra",
                                        "-threads:v", "1", "-f", "rawvideo", "pipe:1"]
    desktop = np.asarray(Image.open(OUT / "desktop.png").convert("RGB"))
    require(list(desktop.shape[:2]) == capture["rect"][2:][::-1], "Unexpected full capture")
    x, y = capture["offsets"][role]
    seen, lamps, last = [], [], None
    with sp.Popen(cmd, stdout=sp.PIPE) as decoder:
        for i, r in enumerate(changes, start=1):
            data = decoder.stdout.read(width*H*4)
            digest = sha256(data).hexdigest()
            require(r["width"] == width and r["height"] == H and r["seq"] == i and digest != last
                    and digest == r["sha256"], f"{role} lossless frame mismatch at {i}")
            last = digest
            raw = np.frombuffer(data, np.uint8).reshape(H, width, 4)
            sample = samples[r["tick"]]
            require(sample[role] == i and r["sample_ns"] == sample["sample_ns"], "Change timestamp mismatch")
            if role == "main":
                seen.append(marker(raw))
            else:
                require(marker(raw)[0] is None, "Video on Cluster")
                lamps.append(cluster_readings(raw))
            if samples[capture["desktop_tick"]][role] == i:
                require(np.array_equal(raw[:, :, 2::-1], desktop[y:y+H, x:x+width]),
                        "Desktop PNG did not match both surfaces at the same tick")
        require(not decoder.stdout.read(1) and decoder.wait(10) == 0, "Extra or corrupt lossless frame")
    for tick in samples:
        if role == "main":
            require(seen[tick["main"]-1] == (tick["frame_id"], tick["levels"]),
                    "Recorded ID did not match recovered Main pixels")
    result = dict(sha256_verified=len(changes), distinct_pixel_hashes=len({r["sha256"] for r in changes}))
    if role == "cluster":
        edges = [r["sample_ns"] for i, r in enumerate(changes) if i and lamps[i] != lamps[i-1]]
        result.update(blink_edges=len(edges), blink_intervals_ms=stats(gaps(edges)))
        require(len(edges) >= 2, "Native indicators did not change")
    return result


def cadence(samples):
    ordered = [s for s in samples if s["frame_id"] is not None]
    require(len(ordered) >= 2, "Missing on-screen index stream")
    ids = [s["frame_id"] for s in ordered]
    counts = Counter(ids)
    changes = [r for i, r in enumerate(ordered) if i == 0 or r["frame_id"] != ids[i-1]]
    times = [r["sample_ns"] for r in changes]
    dt = gaps(times)
    jumps, backward = [], []
    for a, b, delay in zip(changes, changes[1:], dt):
        step = b["frame_id"] - a["frame_id"]
        row = dict(previous=a["frame_id"], next=b["frame_id"], gap_ms=round(delay, 3))
        if step > 1:
            jumps.append(row)
        if step < 0:
            backward.append(row)
    start, end = ordered[0]["tick"], ordered[-1]["tick"]
    central = [i for i in counts if 2*FPS <= i < COUNT-2*FPS]
    misses = sorted(set(range(COUNT))-set(ids))
    clocks = [s["sample_ns"] for s in samples]
    step = gaps(clocks)
    periods = gaps([s["begin_ns"] for s in samples])
    return dict(readings=len(samples), valid_readings=len(ids), first_id=ids[0], last_id=ids[-1],
        distinct_ids=len(counts), source_ids=COUNT, confirmed_pct=round(100*len(counts)/COUNT, 3),
        confirmed_per_source_second=round(len(counts)/SECONDS, 3),
        middle_20s=dict(source_ids=[60, 659], distinct=len(central), per_second=len(central)/20),
        missing_ids=misses, jumps=jumps, backwards=backward,
        repeated_polls=len(ids)-len(changes), nonconsecutive_reappearances=len(changes)-len(counts),
        samples_per_id_histogram=dict(sorted(Counter(counts.values()).items())),
        invalid_inside_video=end-start+1-len(ids), before_video=start, after_video=len(samples)-1-end,
        first_to_last_valid_s=round((ordered[-1]["sample_ns"]-ordered[0]["sample_ns"])/NS, 6),
        polling_begin_ms=stats(periods), begin_outside_10_16ms=sum(t < 10 or t > 16 for t in periods),
        midpoint_ms=stats(step), midpoint_outside_10_16ms=sum(t < 10 or t > 16 for t in step),
        read_ms=stats((r["read_ns"]-r["begin_ns"])/1e6 for r in samples),
        xshm_transaction_ms=stats((r["end_ns"]-r["begin_ns"])/1e6 for r in samples),
        observed_id_gaps_ms=stats(dt),
        slowest_gap=dict(previous=changes[dt.index(max(dt))]["frame_id"],
                          next=changes[dt.index(max(dt))+1]["frame_id"], ms=round(max(dt), 3)))


def decoded_audio(path):
    data = sp.check_output(ffmpeg(path) + ["-vn", "-map", "0:a", "-ac", "2", "-ar", str(RATE),
                            "-f", "s16le", "pipe:1"], timeout=25)
    return np.frombuffer(data, "<i2").reshape(-1, 2)


def envelope(pcm):
    # RMS in 2 ms bins, independent of phase and of LIVI's volume attenuation.
    step = RATE//500
    samples = pcm[:len(pcm)//step*step].astype(float).reshape(-1, step*2)
    return np.sqrt((samples**2).mean(axis=1))


def check_notes(pcm, source):
    env = envelope(pcm)
    require(len(env) >= len(source) and env.max() > 5, "No virtual sink audio")
    similarity = np.correlate(env, source, mode="valid")
    start = int(np.argmax(similarity))
    score = float(np.corrcoef(env[start:start+len(source)], source)[0, 1])
    offset = start * (RATE//500)
    notes = []
    for i, hz in enumerate(TONES):
        begin = offset + i*RATE + RATE//4
        part = pcm[begin:begin+RATE//2].astype(float).mean(axis=1)
        peak = int(np.argmax(np.abs(np.fft.rfft(part*np.hanning(len(part))))))*2
        notes.append(peak)
    matches = sum(abs(a-b) <= 2 for a, b in zip(notes, TONES))
    require(matches == len(TONES) and score > .85, "Audio did not match the synthetic sequence")
    return dict(matched_notes=matches, notes_hz=notes, envelope_r=round(score, 5), onset_ms=start*2)


def check_audio(ledger):
    trace = rows("audio.jsonl")
    with wave.open(str(OUT / "monitor.wav"), "rb") as wav:
        require((wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (RATE, 2, 2),
                "Unexpected monitor format")
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), "<i2").reshape(-1, 2)
    require(all(e["source"] == "a06.monitor" and e["frames"] == (i+1)*960 for i, e in enumerate(trace))
            and len(pcm) == trace[-1]["frames"] and ledger["monitor_origin_ns"] == audio_base(trace)
            and ledger["monitor_samples_trimmed"] == round((ledger["origin_ns"]-audio_base(trace))*RATE/NS),
            "Monitor samples or clock mismatch")
    reference = envelope(decoded_audio(OUT / VIDEO.name)[:SECONDS*RATE])
    return dict(source="a06.monitor", rate=RATE, frames=len(pcm), monitor=check_notes(pcm, reference),
                paired=check_notes(decoded_audio(OUT / "paired.mp4"), reference))


def verify():
    check_source()
    capture, ledger = read("capture.json"), read("vfr.json")
    session = check_session(capture)
    samples, frames = rows("samples.jsonl"), rows("frames.jsonl")
    start = samples[0]["sample_ns"]
    require(capture["count"] == len(samples) and start == ledger["origin_ns"]
            and (capture["end_ns"]-start)//1000 == ledger["end_us"]
            and capture["interval_ns"] == 12_500_000, "Capture clock mismatch")
    for i, r in enumerate(samples):
        require(r["tick"] == i and r["sample_ns"] == (r["begin_ns"]+r["end_ns"])//2
                and r["begin_ns"] < r["end_ns"] <= r["read_ns"]
                and (not i or samples[i-1]["read_ns"] < r["begin_ns"]), "Disordered capture")
    windows, all_ticks = {}, set()
    for role in WIDTHS:
        changes = [e for e in frames if e["screen"] == role]
        ticks = [i for i, r in enumerate(samples) if not i or r[role] != samples[i-1][role]]
        require([e["tick"] for e in changes] == ticks and len(ticks) == capture["frames"][role],
                "Missing window change")
        all_ticks.update(ticks)
        times = [(r["sample_ns"]-start)//1000 for r in changes]
        windows[role] = check_timeline(role, times, ledger)
        windows[role].update(check_pixels(role, changes, samples, capture))
    ticks = sorted(all_ticks)
    windows["paired"] = check_timeline("paired", [(samples[i]["sample_ns"]-start)//1000 for i in ticks], ledger)
    require(strip_ids(OUT / "paired.mp4") == [samples[i]["frame_id"] for i in ticks],
            "Combined viewing copy changed the visual timecodes")
    timing = cadence(samples)
    require(timing["first_to_last_valid_s"] >= 20, "Less than 20 seconds of measured playback")
    return dict(verified=True, source="SIMULATED", renderer="LIVI NATIVE", session=session,
                measurement=timing, vfr=windows, audio=check_audio(ledger))


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
