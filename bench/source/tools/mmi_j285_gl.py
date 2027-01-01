"""Offline inspection of GLES calls made by the unmodified SW0088 renderer."""
import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile

import mmi_j285 as firmware


@dataclass
class Call:
    index: int
    us: int
    cpu: int
    pc: int
    name: str
    rsp: int
    target: int
    args: tuple[int, ...]
    xmm: tuple[int, ...]
    data: bytes | None
    returned: int | None = None
    value: int | None = None
    output: bytes | None = None


def read_trace(path):
    calls, active, end = [], {}, None
    with path.open("rb") as src:
        if src.readline(32) != b"J285GL1\n":
            raise ValueError("Unsupported GLES recording")
        while line := src.readline(1024):
            words = line.decode("ascii").split()
            if words[0] == "F":
                end = tuple(map(int, words[1:]))
                if src.read(1):
                    raise ValueError("Trailing trace data")
                break
            length = int(words[-1])
            if not -1 <= length <= 64 << 20:
                raise ValueError("Unbounded payload")
            blob = src.read(length) if length >= 0 else None
            if length > 0 and len(blob) != length:
                raise EOFError("Incomplete GLES payload")
            index, us = map(int, words[1:3])
            if words[0] == "E" and len(words) == 23 and index == len(calls)+1:
                args = tuple(int(w,16) for w in words[8:18])
                xmm = tuple(int(w,16) for w in words[18:22])
                call = Call(index, us, int(words[3]), int(words[4],16), words[5], int(words[6],16),
                            int(words[7],16), args, xmm, blob)
                calls.append(call)
                active[index] = call
            elif words[0] == "R" and len(words) == 5 and index in active:
                call = active.pop(index)
                if us < call.us:
                    raise ValueError("Return predates call")
                call.returned = us
                call.value = int(words[3], 16)
                call.output = blob
            else:
                raise ValueError(f"Bad GLES record {words[:5]}")
    if not end or len(end) != 8 or end[0] != len(calls) or end[5]+end[3] != len(active):
        raise ValueError(f"Incomplete GLES recording {end}")
    if sum(len(c.data or b"")+len(c.output or b"") for c in calls) != end[7]:
        raise ValueError("Payload byte count differs from writer")
    return calls, end


def u32(data, pos):
    return struct.unpack_from("<I", data, pos)[0]


def shader_records(data):
    pos = 4
    for _ in range(u32(data, 0)):
        length = u32(data, pos + 4)
        if length < 16 or pos + length > len(data):
            raise ValueError("Invalid shader record")
        record = data[pos:pos+length]
        pos += length
        if length < 32 or not record[24:].lstrip().startswith(b"#version"):
            continue
        def block(start):
            n = u32(record, start-4)
            if n == 0 or start+n > len(record):
                raise ValueError("Invalid shader member")
            return record[start:start+n], (start+n+3) & ~3
        vs, after_vs = block(24)
        fs, after_fs = block(after_vs+8)
        binary, _ = block(after_fs+36)
        if not (vs.endswith(b"\0") and fs.endswith(b"\0") and fs.lstrip().startswith(b"#version")):
            raise ValueError("Expected complete vertex and fragment sources")
        yield (u32(record,0) & 65535, vs[:-1], fs[:-1], binary)
    if pos != len(data):
        raise ValueError("Trailing shader data")


def shader_chunks(scene):
    if scene[:4] != b"ESEL" or u32(scene, 16) != 24 or u32(scene, 20) != len(scene):
        raise ValueError("Invalid ESEL scene header")
    pos = 24
    for _ in range(u32(scene,12)):
        kind, length, raw, flags = struct.unpack_from("<4I", scene, pos)
        if length < 24 or pos + length > len(scene):
            raise ValueError("Invalid ESEL chunk bounds")
        if kind == 0x10:
            data = scene[pos+24:pos+length]
            if flags == 9:
                if raw > 16 << 20:
                    raise ValueError("Invalid shader chunk size")
                data = firmware.decompress_lz4(data, raw)
            elif flags or len(data) != raw:
                raise ValueError("Unsupported shader encoding")
            yield from shader_records(data)
        pos += length
    if pos != len(scene):
        raise ValueError("Invalid ESEL chunk count")


def sources():
    """Index the original source pairs by the exact uploaded binary bytes."""
    _, ram, _ = firmware.stage1()
    if hashlib.sha256(ram).hexdigest() != "8addeb04f4d9e613c29e55033336bcbf38fd2067d541064533ced1a868743f78":
        raise ValueError("Mismatched SW0088 RAM disk")
    offset, _, size, raw = struct.unpack_from("<4I", ram, 16+24*51)
    data = firmware.decompress_lz4(ram[offset:offset+size], raw)
    builtin = data[0xb998:0xb998+u32(data, 0xb998+20)]
    assets = firmware.image("66")
    if hashlib.sha256(assets).hexdigest() != firmware.ASSETS_SHA256:
        raise ValueError("Mismatched scene archive")
    with tempfile.TemporaryDirectory(prefix="j285-gl-") as work:
        volume = Path(work)/"66.img"
        volume.write_bytes(assets)
        groups = ("builtin", "CommonShaders", *firmware.PREVIEW_SCENES, "fonts_latin")
        for group in groups:
            scene = builtin if group == "builtin" else firmware._read_scene(volume, group)
            for record in shader_chunks(scene):
                yield group, *record


def replay(calls, output, frame_limit):
    from mmi_j285_angle import Angle, Renderer, png
    output.mkdir()
    angle = Angle()
    try:
        renderer = Renderer(angle, sources())
        renderer.inspect(calls)
        frames = []
        prior = 0
        print(angle.renderer, angle.version)
        for c in calls:
            if c.name != "eselSwap":
                renderer.execute(c)
                continue
            if c.returned is None or c.value is None or (c.value & 0xff) != 1:
                raise ValueError(f"Unconfirmed ESEL presentation at call {c.index}")
            pixels = angle.pixels()
            red, green, blue = (pixels[i::4] for i in range(3))
            rgb_digest = hashlib.sha256(red+green+blue).hexdigest()
            lit = sum(bool(r or g or b) for r,g,b in zip(red,green,blue))
            name = f"replay-{len(frames)+1:04d}.png"
            frame = dict(file=name, request=c.index, us=c.us, returned=c.returned, result=c.value,
                         program_count=renderer.linked, draws=renderer.draws-prior,
                         lit=lit, max_rgb=list(map(max,(red,green,blue))), sha256_planar_rgb=rgb_digest)
            frames.append(frame)
            print(frame, flush=True)
            (output/name).write_bytes(png(pixels))
            prior = renderer.draws
            if len(frames) == frame_limit:
                break
        info = dict(category="HYBRID", source="SW0088 GLES command replay",
                    renderer=angle.renderer, version=angle.version,
                    inactive_uniforms=renderer.inactive, frames=frames)
        (output/"replay.json").write_text(json.dumps(info, indent=2)+"\n")
        print("Inactive host uniforms", renderer.inactive)
    finally:
        angle.close()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--replay", type=Path, help="New directory for HYBRID output")
    parser.add_argument("--frames", type=int, default=12)
    args = parser.parse_args()
    calls, end = read_trace(args.trace)
    print("calls, swaps, missing, overlap, errors, pending, targets, bytes", end)
    print(Counter(c.name for c in calls))
    programs = {blob: (group, n) for group, n, _, _, blob in sources()}
    uploads = [c for c in calls if c.name in ("glProgramBinary", "glProgramBinaryOES")]
    print("Matched program binaries", sum(c.data in programs for c in uploads), "/", len(uploads))
    missing = Counter(c.name for c in calls if c.data is None or c.output is None)
    if missing:
        print("Missing calls/payloads", missing)
    if args.replay:
        if not 1 <= args.frames <= 256:
            parser.error("--frames must be in 1..256")
        replay(calls, args.replay, args.frames)


if __name__ == "__main__":
    main()
