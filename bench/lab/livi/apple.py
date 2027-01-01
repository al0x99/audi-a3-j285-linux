"""Preflight the private G04 stream without exposing, persisting or relaying pixels."""
import hashlib
import json
import os
import resource
import select
import time

from .build import require
from .g04_pipe import APPLE_SIMULATOR, SIMULATED, Receiver


PROFILES = {"standard": (640, 480), "widescreen": (1920, 720)}


def simulate(out, seq, width, height, *, quadrants=False):
    # A transport fixture with deliberate repeats. This is not a UI or a frame-rate test.
    color = (seq + 1) // 2
    if quadrants:
        rows = [b"".join(bytes((color, green, red, 0)) * (width // 2)
                         for red in (90, 213)) for green in (46, 153)]
        raw = b"".join(row * (height // 2) for row in rows)
    else:
        raw = bytes([color, 46, 90, 0]) * (width * height)
    digest = hashlib.sha256(raw).hexdigest()
    header = dict(origin=SIMULATED, seq=seq, mono_ns=time.monotonic_ns(), width=width,
                  height=height, format="BGRX", sha256=digest)
    out.write(json.dumps(header).encode("ascii") + b"\n")
    out.write(raw)
    out.flush()
    return digest


def check_tile(frame, rx):
    """Only calibrate with local generated pixels. Never publish to a vehicle or feed."""
    from .livi_frame import compose

    require(frame.origin == SIMULATED and rx.current(frame), "Expected live calibration frame")
    marker = bytes((39, 93, 177, 255))
    base = marker * (1920 * 720)
    output, rect = compose(base, dict(width=frame.width, height=frame.height), frame.pixels)
    target = {(640, 480): (774, 291, 372, 279), (1920, 720): (712, 337, 496, 186)}
    x, y, w, h = target[frame.width, frame.height]
    require(rect == (x, y, w, h) and len(output) == len(base), "Unexpected calibration dimensions")
    # Independent reference, skipping only the bilinear filter at the two internal edges.
    outside = memoryview(output)
    color = (frame.seq + 1) // 2
    valid = 0
    for row in range(291, 570):
        start = (row * 1920 + 712) * 4
        line = outside[start:start + 496 * 4]
        if y <= row < y + h:
            left = (x - 712) * 4
            require(not any(line[:left]) and not any(line[left + w * 4:]), "Unexpected side padding")
            if abs(2 * (row - y) + 1 - h) > 4:
                green = 46 if row - y < h // 2 else 153
                span = w // 2 - 2
                for off, red in ((0, 90), (w - span, 213)):
                    at = left + 4 * off
                    require(line[at:at + 4 * span] == bytes((color, green, red, 0)) * span,
                            "Calibration color or orientation mismatch")
                    valid += span
        else:
            require(not any(line), "Unexpected vertical padding")
    restored = bytearray(output)
    for row in range(291, 570):
        at = (row * 1920 + 712) * 4
        restored[at:at + 496 * 4] = marker * 496
    require(restored == base and rx.current(frame), "Modified background or expired calibration")
    return dict(rect=rect, color_pixels=valid, padding_pixels=496 * 279 - w * h,
                background_pixels=1920 * 720 - 496 * 279)


def dual_check(profile):
    """Exercise independent synthetic Main and Alt1 pipes. No capture, forwarding or disk output."""
    from contextlib import ExitStack

    secondary = PROFILES[profile]
    primary = (800, 480) if profile == "standard" else secondary
    stats = {role: dict(size=size, frames=0, changes=0, withdraws=0)
             for role, size in (("main", primary), ("alt1", secondary))}

    with ExitStack() as stack:
        def channel(role):
            width, height = stats[role]["size"]
            r, w = os.pipe()
            writer = stack.enter_context(os.fdopen(w, "wb"))
            reader = stack.enter_context(Receiver(r, width=width, height=height, expected_origin=SIMULATED))
            return role, writer, reader

        def advance(pipe, seq):
            role, out, rx = pipe
            expected = simulate(out, seq, *stats[role]["size"], quadrants=role == "alt1")
            frame = rx.wait_next(seq - 1)
            require(frame is not None and frame.seq == seq and frame.sha256 == expected
                    and frame.pixels_changed == (seq % 2 == 1), f"Invalid {role} calibration frame")
            if role == "alt1":
                stats[role]["tile"] = check_tile(frame, rx)
            else:
                pixel = bytes(((seq + 1) // 2, 46, 90, 0))
                require(frame.pixels == pixel * (frame.width * frame.height), "Unexpected Main pixels")
            stats[role]["frames"] += 1
            stats[role]["changes"] += int(frame.pixels_changed)
            return frame

        def retire(pipe, frame):
            role, out, rx = pipe
            out.close()
            require(rx.wait_next(frame.seq) is None and rx.reason == "eof"
                    and rx.latest() is None and not rx.current(frame), f"Stale {role} frame")
            stats[role]["withdraws"] += 1

        main = channel("main")
        previous = None
        pairs = 0
        for offset in (0, 8):
            alt = channel("alt1")
            for seq in range(1, 7):
                primary_frame = advance(main, offset + seq)
                secondary_frame = advance(alt, seq)
                require(primary_frame.sha256 != secondary_frame.sha256
                        and main[2].current(primary_frame) and alt[2].current(secondary_frame)
                        and not main[2].current(secondary_frame) and not alt[2].current(primary_frame)
                        and not alt[2].current(previous), "Crossed streams or stale generation")
                pairs += 1
            if not offset:
                retire(alt, secondary_frame)
                previous = secondary_frame
                for seq in (7, 8):
                    advance(main, seq)
                    require(alt[2].latest() is None, "Disconnected Alt1 reappeared")
            else:
                retire(main, primary_frame)
                for seq in (7, 8):
                    secondary_frame = advance(alt, seq)
                    require(main[2].latest() is None, "Disconnected Main reappeared")
                retire(alt, secondary_frame)
    return dict(ok=True, profile=profile, claimed_origin=SIMULATED, origin_authenticated=False,
                iphone=False, recording=False, csi=False, a1=False, simultaneous_pairs=pairs,
                streams=stats, scope="Two independent local fixtures, explicit Alt1 reopen, in-memory GNAV only.")


def run(args):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    demo = args.operation == "check"
    if demo and args.dual:
        return dual_check(args.profile)
    compose = demo and args.compose
    width, height = PROFILES[args.profile]
    if demo:
        read_fd, write_fd = os.pipe()
        writer = os.fdopen(write_fd, "wb")
    else:
        require(args.reviewed_window, "Review the authorized test window before using --reviewed-window")
        require(not os.isatty(0), "Expected an anonymous G04 input pipe on stdin")
        read_fd, writer = 0, None
        # The authorized exporter may still be opening its selected surface.
        require(select.select([read_fd], [], [], 30)[0], "No G04 stream within 30 seconds")
    origin = SIMULATED if demo else APPLE_SIMULATOR
    result = dict(ok=False, profile=args.profile, width=width, height=height, claimed_origin=origin,
                  origin_authenticated=False, iphone=False, recording=False, frames=0, changes=0,
                  skipped=0, scope="Local G04 transport only. No display, pairing or provenance proof.")
    last_seq = 0
    if compose:
        result["tile"] = dict(frames=0, csi=False, a1=False, scope="In-memory synthetic GNAV composition")
    try:
        with Receiver(read_fd, width=width, height=height, expected_origin=origin) as rx:
            while result["frames"] < 12:
                expected = simulate(writer, last_seq + 1, width, height, quadrants=compose) if demo else None
                frame = rx.wait_next(last_seq)
                if frame is None:
                    result["reason"] = rx.reason or "unavailable"
                    break
                if demo:
                    require(frame.sha256 == expected and frame.pixels_changed == (frame.seq % 2 == 1),
                            "Synthetic G04 check mismatch")
                    if compose:
                        tile = result["tile"]
                        tile.update(check_tile(frame, rx))
                        tile["frames"] += 1
                result["skipped"] += frame.seq - last_seq - 1
                last_seq = frame.seq
                result["frames"] += 1
                result["changes"] += int(frame.pixels_changed)
                del frame
            else:
                result["ok"] = True
            if demo and result["ok"]:
                writer.close()
                require(rx.wait_next(last_seq) is None and rx.reason == "eof" and rx.latest() is None,
                        "G04 test frame still visible after EOF")
                result["withdrawn_on_eof"] = True
    finally:
        if writer is not None:
            writer.close()
    return result
