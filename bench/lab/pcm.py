"""Identify one continuous digital recording against the paired USB image, offline.

    taskset -c 0 .local-mmi/linux/venv/bin/python -B lab/pcm.py monitor.wav --expected TRACK07.WAV
    python -B lab/pcm.py capture.wav --image /path/to/media.img --gain 1 --start-frame 48000

load_wavs(image) returns {filename: complete WAV bytes}. verify(capture, image,
expected=..., gain=...) accepts a WAV path or WAV bytes and returns the CLI JSON.
Use an independently calibrated linear gain (default 0.2, unity for direct copies).
Select [start-frame, end-frame) on the original 48 kHz stereo S16 WAV to separate
play, pause and seek. Never join disjoint intervals. Exit 0 means a unique match,
1 a negative or inconclusive result (including silence), 2 invalid input.

G5 A/B are preferred. A seek or shorter excerpt needs two disjoint seconds,
searched at all positions on all ten tracks. One lag applies to the whole span:
capture frame = reference frame + lag_frames. Ranges exclude their upper end.
Null dB for zero energy denotes minus infinity. Silence cannot identify a track.
Besides G5, reject incoherent active 20 ms blocks and require evidence of the
small signed L-R difference (side correlation >= 0.05) on this digital path.
Track duration includes quiet blocks. The result covers only observed PCM.
Delivery, USB provenance, routing and physical playback need separate evidence.
See docs/evidence/G5-browser-audio.md and G2-usb.md.
"""
import argparse
from hashlib import sha256
import json
import math
from pathlib import Path
import struct

import numpy as np


IMAGE = Path(__file__).resolve().parents[1] / ".local-mmi/paired/media.img"
IMAGE_SHA256 = "2a25152ba1a3f9ca6ae7bbcf1a463f7b0efb130c61c4960c661aa9afbd73bfca"
WAV_SHA256 = {
    "TRACK.WAV": "b8cd0ee1b6c45805418efb4a5b1f71d505653c7376ba32b0e0d91e87de525c99",
    "TRACK02.WAV": "e1cc54eb4da5f3e225512f92d11d60e0a4fff0d564f0deab5aead40068a365d8",
    "TRACK03.WAV": "46cd462cf760af5ab36ff9ebf8c2c61e8d3da730646ff03243513d35317fdb50",
    "TRACK04.WAV": "85ba9e64c11dd47020f3591ae180cf789b9618667511d29e11efa9ff721b7547",
    "TRACK05.WAV": "7c0379629d9c08dc6487c46feb40ed93bf5977f89a43b7de076486b4741c2abc",
    "TRACK06.WAV": "32657bbe61a5fc458034899ac15d0c830f402867d80a8454a35efe4e2b345de1",
    "TRACK07.WAV": "6ab0634fc3d08c84867d878c249bc02f58f4bda802b879ca34b363f016447095",
    "TRACK08.WAV": "4062d1c4edea0508d707cfa495696a93b1e8f8e57718e425ad4feef5db976aef",
    "TRACK09.WAV": "22ce0ed7e3c2896e21976891e405039c58e052bfdaaffae5814a5cc52342a223",
    "TRACK10.WAV": "b30e65e51d45453de4a70288c17c61ca8f10f77c70977309116749af7eca23fd",
}
RATE, BLOCK = 48_000, 960
AB = (12_000, 72_000)
LATER = (4 * RATE, 8 * RATE, 11 * RATE)
MIN_R, MIN_MARGIN, MIN_SIDE = .98, .10, .05
QUIET_POWER = 32768**2 * 1e-8  # -80 dBFS
ACTIVE_POWER = 32768**2 * 1e-6  # -60 dBFS


def load_wavs(image=IMAGE) -> dict[str, bytes]:
    """Verify the image and all ten complete WAV hashes before returning FAT16 file bytes."""
    with Path(image).open("rb") as source:
        disk = source.read(64 * 1024**2 + 1)
    if sha256(disk).hexdigest() != IMAGE_SHA256:
        raise ValueError("Unexpected paired media.img SHA-256")
    # G4 verified this root directory and contiguous 1 KiB cluster chains for this digest.
    files = {}
    for pos in range(1_306_112, 1_322_496, 32):
        if disk[pos+8:pos+11] != b"WAV":
            continue
        name = disk[pos:pos+8].rstrip().decode("ascii") + ".WAV"
        cluster, size = struct.unpack_from("<HI", disk, pos + 26)
        start = 1_322_496 + (cluster - 2) * 1024
        data = disk[start:start+size]
        if name in files or sha256(data).hexdigest() != WAV_SHA256.get(name):
            raise ValueError(f"Unexpected FAT file or SHA-256 for {name}")
        files[name] = data
    if files.keys() != WAV_SHA256.keys():
        raise ValueError("Incomplete paired USB catalog")
    return files


def _pcm(data):
    """Check exact bit depth and chunk bounds, including metadata after the PCM."""
    if (len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE"
            or struct.unpack_from("<I", data, 4)[0] + 8 != len(data)):
        raise ValueError("Truncated or inconsistent RIFF/WAVE")
    pos, formatted, samples = 12, False, None
    while pos + 8 <= len(data):
        kind, size = struct.unpack_from("<4sI", data, pos)
        pos += 8
        chunk = memoryview(data)[pos:pos+size]
        pos += size + (size & 1)
        if pos > len(data):
            raise ValueError("Truncated WAV chunk")
        if kind == b"fmt ":
            if formatted or size < 16:
                raise ValueError("Invalid WAV format chunk")
            tag, channels, rate, byte_rate, align, bits = struct.unpack_from("<HHIIHH", chunk)
            if tag == 0xfffe and size >= 40:  # WAVE_FORMAT_EXTENSIBLE, PCM subtype
                extra, valid, mask = struct.unpack_from("<HHI", chunk, 16)
                if (22 <= extra <= size - 18 and valid == 16 and mask in (0, 3)
                        and chunk[24:40] == bytes.fromhex("0100000000001000800000aa00389b71")):
                    tag = 1
            if (tag, channels, rate, byte_rate, align, bits) != (1, 2, RATE, RATE * 4, 4, 16):
                raise ValueError("Expected 48000 Hz stereo S16 PCM WAV")
            formatted = True
        elif kind == b"data":
            if not formatted or samples is not None or size % 4:
                raise ValueError("Invalid or ambiguous PCM data chunk")
            samples = np.frombuffer(chunk, dtype="<i2").reshape(-1, 2)
    if pos != len(data) or samples is None:
        raise ValueError("Incomplete WAV")
    return samples


def _power(samples):
    """Per-channel mean square in 20 ms blocks, including the actual final partial block."""
    starts = np.arange(0, len(samples), BLOCK)
    totals = np.add.reduceat(np.square(samples, dtype=float), starts, axis=0)
    return totals / np.minimum(BLOCK, len(samples) - starts)[:, None]


def _onset(samples, power):
    # A quiet pre-roll may contain dither above the RMS threshold at individual frames.
    block = BLOCK * int(np.argmax((power >= QUIET_POWER).any(axis=1)))
    threshold = math.sqrt(QUIET_POWER)
    if block:
        threshold = max(threshold, np.abs(samples[block-BLOCK:block].astype(float)).max())
    values = np.abs(samples[block:block+BLOCK].astype(float))
    return block + int(np.argmax((values > threshold).any(axis=1)))


def _db(power):
    return 10 * math.log10(power) if power else None


def _sums(values):
    total = np.cumsum(np.r_[0., values])
    return total[RATE:] - total[:-RATE]


def _search(fixed, moving, anchors, low, high):
    """Maximize the worst signed Pearson coefficient at ONE common integer lag."""
    from scipy.signal import correlate  # Loading the catalog or checking silence needs no FFT.

    low = max(low, -anchors[0])
    high = min(high, len(moving) - anchors[-1] - RATE)
    if low > high:
        return None, None, [None, None]
    scores = np.ones((2, high - low + 1))
    for start in anchors:
        for ch in (0, 1):
            x = fixed[start:start+RATE, ch].astype(float)
            x -= x.mean()
            y = moving[start+low:start+high+RATE, ch].astype(float)
            energy = _sums(y * y) - _sums(y)**2 / RATE
            denom = np.sqrt(np.maximum(energy, 0) * np.sum(x * x))
            dots = correlate(y, x, mode="valid", method="fft")
            r = np.divide(dots, denom, out=np.full_like(dots, -np.inf), where=denom > 0)
            scores[ch] = np.minimum(scores[ch], r)
    joint = scores.min(axis=0)
    peak = int(joint.argmax())
    channels = [float(v) if np.isfinite(v) else None for v in scores.max(axis=1)]
    if not np.isfinite(joint[peak]):
        return None, None, channels
    return float(joint[peak]), low + peak, channels


def _rank(tracks, captured, onset):
    # Remove long pre-roll from the search cost, retaining +/- 250 ms about the estimate.
    latest = min(onset, len(captured) - AB[-1] - RATE)
    center = max(0, latest - RATE // 4)
    ranking = {name: _search(x, captured, AB, center - RATE // 4, center + RATE // 4)
               for name, x in tracks.items()}
    if any(score is not None and score >= MIN_R for score, _, _ in ranking.values()):
        return "A+B", ranking, AB

    # A recording may start mid-track. Fix two windows on the recording instead.
    first = min(onset, len(captured) - 2 * RATE)
    second = min(first + RATE + RATE // 4, len(captured) - RATE)
    for name, x in tracks.items():
        score, lag, channels = _search(captured, x, (first, second), -first, len(x))
        ranking[name] = score, -lag if lag is not None else None, channels
    return "excerpt", ranking, (first, second)


def _side_score(x, y, gain, width):
    # These WAVs are nearly mono. Swapping or duplicating L/R can score > 0.99999.
    ref = np.subtract(x[:, 0], x[:, 1], dtype=float).reshape(-1, width)
    observed = (y[:, 0] / gain[0] - y[:, 1] / gain[1]).reshape(-1, width)
    ref -= ref.mean(axis=1, keepdims=True)
    observed -= observed.mean(axis=1, keepdims=True)
    scale = np.sqrt(np.sum(ref**2, axis=1) * np.sum(observed**2, axis=1))
    return np.divide((ref * observed).sum(axis=1), scale, out=np.zeros_like(scale), where=scale > 0)


def _fit(reference, captured, calibration):
    x = reference - reference.mean(axis=0)
    y = captured - captured.mean(axis=0)
    xx, yy, xy = (a.sum(axis=0) for a in (x*x, y*y, x*y))
    if np.any(xx == 0) or np.any(yy == 0):
        return dict(issue="constant_window")
    r = xy / np.sqrt(xx * yy)
    gain = xy / xx
    error = np.sum((y - gain * x)**2, axis=0) / yy
    result = dict(pearson=r.tolist(), gain=gain.tolist(), residual_db=[_db(v) for v in error])
    if min(r) < MIN_R:
        result["issue"] = "correlation_below_threshold"
    elif np.any(abs(20 * np.log10(gain / calibration)) > 1):
        result["issue"] = "gain_out_of_range"
    elif max(error) > 1e-3:
        result["issue"] = "residual_above_minus_30_db"
    else:
        result["side_pearson"] = float(_side_score(x, y, gain, len(x))[0])
        if result["side_pearson"] < MIN_SIDE:
            result["issue"] = "channel_disagreement"
    return result


def _check_blocks(out, ref, captured, start):
    out["fit"] = _fit(ref, captured, out["calibrated_gain"])
    p, q = _power(ref), _power(captured)
    active = p > ACTIVE_POWER
    predicted = p * out["calibrated_gain"]**2
    bad = active & ((q < predicted * 10**(-3/10)) | (q > predicted * 10**(3/10)))
    issue = "missing_segment" if np.any(bad & (q < QUIET_POWER)) else "level_out_of_range"
    if not bad.any() and "issue" not in out["fit"]:
        # RMS alone misses short dropouts and polarity changes between the G5 windows.
        # Keep the global gain and lag. Allow one S16 unit of quantization noise.
        gain = out["fit"]["gain"]
        error = _power(captured - ref * gain)
        bad = error > 1 + (1 - MIN_R**2) * q
        issue = "block_waveform_mismatch"
        count = len(ref) // BLOCK * BLOCK
        side = _side_score(ref[:count], captured[:count], gain, BLOCK)
        tail = len(ref) - count
        if tail:
            # Use the actual final interval, without padding it with silent stereo pairs.
            side = np.append(side, _side_score(ref[count:], captured[count:], gain, tail))
        discordant = (side < MIN_SIDE) & active.any(axis=1)
        if discordant.any():
            bad |= discordant[:, None]
            issue = "channel_disagreement"
    failed = np.flatnonzero(bad.any(axis=1))
    out.update(blocks=len(p), active_blocks=int(active.any(axis=1).sum()), bad_blocks=len(failed))
    if len(failed):
        out["first_bad_reference_frame"] = start + int(failed[0]) * BLOCK
        return issue


def _compare(out, x, y, lag, anchors):
    offset = out["segment"][0]
    begin = max(0, lag)
    end = min(len(y), lag + len(x))
    if out["method"] == "excerpt":
        begin = max(begin, anchors[0])
        anchors = tuple(start - lag for start in anchors)
    start, stop = begin - lag, end - lag
    out.update(lag_frames=lag + offset, reference_frames=len(x),
               observed=dict(capture=[offset + begin, offset + end], reference=[start, stop]),
               windows=[])
    for pos in sorted(set(anchors + AB + LATER)):
        if start <= pos and pos + RATE <= stop:
            fit = _fit(x[pos:pos+RATE], y[pos+lag:pos+lag+RATE], out["calibrated_gain"])
            at = offset + pos + lag
            out["windows"].append(dict(reference=[pos, pos + RATE], capture=[at, at + RATE],
                                       reference_pcm_sha256=sha256(x[pos:pos+RATE]).hexdigest(), **fit))
    issue = _check_blocks(out, x[start:stop], y[begin:end], start)
    if issue:
        return issue
    for window in out["windows"]:
        if "issue" in window:
            return window["issue"]
    if any(len(part) and np.any(_power(part) >= QUIET_POWER) for part in (y[:begin], y[end:])):
        return "signal_outside_track"
    return out["fit"].get("issue")


def verify(capture, image=IMAGE, *, expected=None, gain=.2, start_frame=0, end_frame=None) -> dict:
    """Check one continuous interval. Expected filename is checked only after blind ranking."""
    out = dict(passed=False, status="invalid", expected=expected, rate_hz=RATE, scope="observed_pcm")

    def reject(status, reason):
        return dict(out, status=status, reason=reason)

    if expected is not None and expected not in WAV_SHA256:
        return reject("invalid", "unknown_expected_track")
    if not math.isfinite(gain) or not 0 < gain <= 1:
        return reject("invalid", "invalid_calibrated_gain")
    if start_frame < 0 or (end_frame is not None and end_frame < start_frame):
        return reject("invalid", "invalid_frame_range")
    out["calibrated_gain"] = gain
    if capture is None:
        return reject("missing", "capture_not_found")
    try:
        data = capture if isinstance(capture, bytes) else Path(capture).read_bytes()
        if not data:
            return reject("missing", "empty_capture")
        samples = _pcm(data)
    except FileNotFoundError:
        return reject("missing", "capture_not_found")
    except (OSError, ValueError) as exc:
        return reject("invalid", f"Invalid WAV: {exc}")
    stop = len(samples) if end_frame is None else end_frame
    out.update(capture_sha256=sha256(data).hexdigest(), capture_frames=len(samples),
               segment=[start_frame, stop])
    if start_frame >= stop or stop > len(samples):
        return reject("missing", "segment_not_recorded")
    y = samples[start_frame:stop]
    power = _power(y)
    peak = power.max(axis=0)
    out["max_block_dbfs"] = [_db(v / 32768**2) for v in peak]
    if max(peak) < QUIET_POWER:
        if len(y) < RATE:
            return reject("inconclusive", "less_than_one_second_of_quiet")
        return reject("silence", "both_channels_below_minus_80_dbfs")
    if min(peak) < QUIET_POWER:
        return reject("mismatch", "channel_disagreement")
    if np.any(y.max(axis=0) == y.min(axis=0)):
        return reject("mismatch", "constant_channel")
    if len(y) < 2 * RATE:
        return reject("inconclusive", "need_two_disjoint_seconds")

    try:
        tracks = {name: _pcm(wav) for name, wav in load_wavs(image).items()}
    except (OSError, ValueError) as exc:
        return reject("invalid", f"Invalid reference: {exc}")
    method, ranking, anchors = _rank(tracks, y, _onset(y, power))
    out.update(image_sha256=IMAGE_SHA256, method=method,
               scores={name: row[0] for name, row in ranking.items()})
    ranked = sorted((score, name) for name, (score, _, _) in ranking.items() if score is not None)
    if not ranked:
        return reject("inconclusive", "no_two_variable_windows")
    score, name = ranked[-1]
    out.update(candidate=name, score=score, reference_sha256=WAV_SHA256[name])
    if score < MIN_R:
        if any(c is not None and c >= MIN_R for _, _, channels in ranking.values() for c in channels):
            return reject("mismatch", "channel_disagreement")
        return reject("mismatch", "correlation_below_threshold")
    if len(ranked) != len(tracks):
        return reject("inconclusive", "incomplete_ranking")
    out.update(runner_up=ranked[-2][1], margin=score - ranked[-2][0])
    if out["margin"] < MIN_MARGIN:
        return reject("inconclusive", "ambiguous_track")
    issue = _compare(out, tracks[name], y, ranking[name][1], anchors)
    if issue:
        return reject("mismatch", issue)
    if expected and name != expected:
        return reject("mismatch", "unexpected_track")
    coverage = "track_duration" if out["observed"]["reference"] == [0, len(tracks[name])] else "excerpt"
    return dict(out, passed=True, status="matched", track=name, coverage=coverage)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--image", type=Path, default=IMAGE)
    parser.add_argument("--expected", help="USB filename, e.g. TRACK07.WAV")
    parser.add_argument("--gain", type=float, default=.2)
    parser.add_argument("--start-frame", type=int, default=0)
    parser.add_argument("--end-frame", type=int)
    result = verify(**vars(parser.parse_args()))
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result["passed"] else 2 if result["status"] == "invalid" else 1


if __name__ == "__main__":
    raise SystemExit(main())
