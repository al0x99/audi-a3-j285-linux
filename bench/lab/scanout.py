"""Sample real A1 presentations on the host CLOCK_MONOTONIC timebase."""
import os
from pathlib import Path
import re
import stat

if __package__:
    from .timebase import number, verified
else:
    from timebase import number, verified


TAIL_BYTES = 512 * 1024
MAX_AGE_US = 2_500_000
WINDOW_US = 10_000_000


def _fields(line):
    fields = [field.split(b"=", 1) for field in line.split()[2:]]
    row = dict(fields)
    if len(row) != len(fields):
        raise ValueError("Duplicate A1 field")
    return row


def _check(row, proof, previous):
    if not proof:
        raise ValueError("Missing or duplicate A1 proof")
    if b"us" in proof and number(proof, b"us") != number(row, b"us"):
        raise ValueError("A1 proof and presentation timestamps disagree")
    if not (verified(row, proof) and re.fullmatch(rb"[0-9a-f]{8}", proof[b"scan"])
            and re.fullmatch(rb"[0-9a-f]{8}", row[b"live"])):
        raise ValueError("Invalid A1 DMA, CRC, GGTT or draw evidence")
    if not number(row, b"fragments") or not number(row, b"latch"):
        raise ValueError("Empty A1 latch")
    if previous and (number(row, b"latch") != number(previous, b"latch") + 1
                     or any(number(row, k) <= number(previous, k)
                            for k in (b"us", b"tick", b"frame", b"draws", b"fragments"))):
        raise ValueError("Interrupted A1 latch sequence or stalled rendering")


def _measure(lines, now_us, clipped):
    result = dict(status="OFFLINE", n=0, window_s=0, fps=None)
    proofs = {}
    stamps = []
    previous = checkpoint = None
    for line in lines:
        if line.startswith(b"APL scan ticks="):
            checkpoint = line
            clipped = False
            continue
        if not line.startswith((b"APL proof ", b"APL present ")):
            continue
        stamp = None
        try:
            row = _fields(line)
            key = number(row, b"tick"), number(row, b"frame")
            if line.startswith(b"APL proof "):
                clipped = False
                if key in proofs:
                    proofs[key] = None
                    raise ValueError("Duplicate A1 proof")
                proofs[key] = row
                continue

            checkpoint = None
            stamp = number(row, b"us")
            proof = proofs.get(key)
            proofs[key] = None  # A failed presentation consumes its proof too.
            if stamp > now_us:
                raise ValueError("Future A1 timestamp")
            if row[b"pending"] != b"0" or row[b"resets"] != b"0":
                raise ValueError("Pending A1 work or reset")
            if clipped or not number(row, b"different"):
                # The tail can start between proof and present. Uniform boot
                # buffers also have no proof and cannot seed the rate window.
                clipped = False
                previous = None
                stamps.clear()
                result.update(status="STALE", latch=number(row, b"latch"))
                continue
            _check(row, proof, previous)
            if previous and stamp - number(previous, b"us") > MAX_AGE_US:
                stamps.clear()
            previous = row
            if now_us - stamp <= WINDOW_US:
                stamps.append(stamp)
            result.update(status="STALE", latch=number(row, b"latch"))
        except (KeyError, ValueError) as exc:
            clipped = False
            previous = None
            stamps.clear()
            result.update(status="ERROR", last_error=str(exc), error_us=stamp)

    # A checkpoint can outlive the last presentation by minutes. It has no
    # host timestamp, and its ticks run on a separate, possibly scaled clock.
    if checkpoint:
        try:
            scan = _fields(checkpoint)
            latch = number(scan, b"latches")
            if any(scan.get(k, b"0") != b"0" for k in (b"pending", b"resets", b"errors")):
                raise ValueError("A1 scan error, pending work or reset")
            if previous and (latch != number(previous, b"latch")
                             or number(scan, b"ticks") < number(previous, b"tick")):
                raise ValueError("A1 scan and presentation disagree")
            if latch and result["status"] == "OFFLINE":
                result.update(status="STALE", latch=latch)
        except (KeyError, ValueError) as exc:
            result.update(status="ERROR", last_error=str(exc), error_us=None)

    if previous and result["status"] != "ERROR":
        stamp = number(previous, b"us")
        seconds = (stamp - stamps[0]) / 1e6 if stamps else 0
        result.update(last_us=stamp, age_ms=(now_us - stamp) / 1000, n=len(stamps), window_s=seconds)
        if len(stamps) >= 2 and now_us - stamp <= MAX_AGE_US:
            result.update(status="LIVE", fps=(len(stamps) - 1) / seconds)
    if result.get("error_us") is not None and result["error_us"] <= now_us:
        result["error_age_ms"] = (now_us - result["error_us"]) / 1000
    return result


def sample(root: Path, now_us: int) -> dict:
    """Read one bounded snapshot without carrying proofs or rates between VMs.

    LIVE requires two consecutive verified latches. The rate covers their
    unbroken sequence within the last ten host seconds, including redraws
    with identical pixels. A scan alone can only identify a stale latch.
    """
    path = root / "qemu.log"
    offline = dict(status="OFFLINE", n=0, window_s=0, fps=None)
    try:
        initial = path.lstat()
        if root.is_symlink() or not stat.S_ISREG(initial.st_mode):
            return offline
        with path.open("rb", buffering=0) as stream:
            snapshot = os.fstat(stream.fileno())
            if not os.path.samestat(initial, snapshot):
                return offline
            start = max(0, snapshot.st_size - TAIL_BYTES)
            stream.seek(start)
            data = stream.read(snapshot.st_size - start)
            if len(data) != snapshot.st_size - start:
                return offline
            # Drop a possible partial first line and the writer's unfinished last line.
            lines = data.split(b"\n")
            result = _measure(lines[1 if start else 0:-1], now_us, start > 0)
            current = path.lstat()
            if not os.path.samestat(snapshot, current) or current.st_size < snapshot.st_size:
                return offline
            return result
    except FileNotFoundError:
        return offline
    except OSError:
        return dict(offline, status="ERROR", last_error="Cannot read A1 log")
